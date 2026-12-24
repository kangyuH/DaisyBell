"use strict";
const $ = (id) => document.getElementById(id);
// Only appearance preferences are shared between projects on this browser.
const appearance = (() => {
  function read(key) {
    try {
      return localStorage.getItem(key);
    } catch {
      return null;
    }
  }
  function save(key, value) {
    try {
      if (value === null) localStorage.removeItem(key);
      else localStorage.setItem(key, String(value));
    } catch {
      // Storage may be blocked. Keep the setting for this tab.
    }
  }

  const root = document.documentElement;
  const isDark = () => root.dataset.theme === "dark";
  root.dataset.theme = read("daisy.theme") === "dark" ? "dark" : "light";
  function toggleTheme() {
    root.dataset.theme = isDark() ? "light" : "dark";
    save("daisy.theme", root.dataset.theme);
  }
  function themeLabel() {
    const dark = isDark();
    const icon = dark
      ? '<circle cx="12" cy="12" r="4.5"/><path d="M12 1v3m0 16v3M1 12h3m16 0h3M4.2 4.2l2.1 2.1m11.4 11.4 2.1 2.1m0-15.6-2.1 2.1M6.3 17.7l-2.1 2.1"/>'
      : '<path d="M20.9 14.1A9.3 9.3 0 0 1 9.9 3.1a9.1 9.1 0 1 0 11 11Z"/>';
    return '<svg viewBox="0 0 24 24" aria-hidden="true">' + icon + "</svg>" +
      (dark ? "日间模式" : "黑夜模式");
  }

  // Remember a proportion rather than a pixel width so resizing the window
  // doesn't lose the user's preferred split.
  function splitter(id, initial) {
    const container = $(id), grip = $(id + "-split");
    const key = "daisy.width." + id;
    const saved = Number(read(key));
    let fraction = saved > 0 && saved <= 0.47 ? saved : initial;
    let drag = null;
    function resize(requested) {
      const width = container.clientWidth;
      if (!width || !grip.offsetWidth) return;
      const min = 300;
      // Keep 520px for the reader when possible. Compact desktops can use
      // the existing narrow reader layout down to the mobile breakpoint.
      const max = Math.floor(Math.min(width * 0.47, Math.max(width * 0.44, width - grip.offsetWidth - 520)));
      const left = Math.max(min, Math.min(max, Math.round(requested ?? width * fraction)));
      if (requested != null) fraction = left / width;
      container.style.setProperty("--pane-width", left + "px");
      grip.setAttribute("aria-valuemax", max);
      grip.setAttribute("aria-valuenow", left);
      grip.setAttribute("aria-valuetext", left + " 像素");
    }
    function reset() {
      fraction = initial;
      save(key, null);
      resize();
    }
    grip.addEventListener("pointerdown", (e) => {
      if (!e.isPrimary || e.button !== 0 || drag) return;
      drag = { id: e.pointerId, x: e.clientX, start: container.firstElementChild.offsetWidth, fraction };
      grip.setPointerCapture(e.pointerId);
      grip.classList.add("dragging");
    });
    grip.addEventListener("pointermove", (e) => {
      if (drag?.id === e.pointerId) resize(drag.start + e.clientX - drag.x);
    });
    grip.addEventListener("lostpointercapture", (e) => {
      if (drag?.id !== e.pointerId) return;
      if (fraction !== drag.fraction) save(key, fraction);
      drag = null;
      grip.classList.remove("dragging");
    });
    grip.addEventListener("pointercancel", (e) => {
      if (drag?.id === e.pointerId) {
        fraction = drag.fraction;
        resize();
      }
    });
    grip.addEventListener("dblclick", reset);
    grip.addEventListener("keydown", (e) => {
      if (e.altKey || e.metaKey || e.ctrlKey) return;
      if (e.key === "Enter") reset();
      else {
        const current = container.firstElementChild.offsetWidth;
        const next = { ArrowLeft: current - 16, ArrowRight: current + 16, Home: 0, End: Infinity };
        if (!Object.hasOwn(next, e.key)) return;
        resize(next[e.key]);
        save(key, fraction);
      }
      e.preventDefault();
      e.stopPropagation();
    });
    const observer = new ResizeObserver(() => resize());
    observer.observe(grip);
    observer.observe(container);
  }
  splitter("board", 0.35);
  splitter("mailbox", 0.31);
  return { toggleTheme, themeLabel };
})();

const all = (key) => state.data?.[key] || [];
const state = {
  token: "",
  project: "",
  libraries: new Map(),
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
  if (!$("daily").hidden && message) {
    reader.toast(message);
    return;
  }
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
    reader.update();
    for (const node of document.querySelectorAll("[data-person]"))
      node.textContent = state.displayNames.get(node.dataset.person) || node.title;
  } catch {
    // Older instances may supply their own optional display-name directory.
  }
}

async function refresh({ observedDispatcher = null, followLatest = false, loadNames = false } = {}) {
  const stamp = ++state.clock;
  const data = await api(url("/snapshot"));
  if (stamp !== state.clock) return;
  // Older servers omit the paired status. Only a pre-snapshot poll is a safe
  // fallback revision, even if we need a later request to render the controls.
  const paired = data.dispatcher ?? observedDispatcher;
  const dispatcher = paired ?? (data.permissions?.includes("read") ? await api(url("/dispatcher")) : null);
  if (stamp !== state.clock) return;
  const enteringProject = !state.data;
  const oldSteps = steps();
  const atLatestEnd = followLatest && !document.querySelector("dialog[open]") && $("tree-time").value === "latest" &&
    (!oldSteps.length || (!state.initial && state.cursor === oldSteps.at(-1)));
  state.data = data;
  if (Array.isArray(data.display_names)) state.displayNames = displayNameMap(data.display_names);
  state.dispatcher = dispatcher;
  state.snapshotRevision = paired?.revision ?? null;
  renderDispatcher();
  rebuildIndex();
  if (enteringProject) $("tree-time").value = "latest";
  if (enteringProject || atLatestEnd) {
    if (!all("batches").length && all("messages").length) state.mode = "message";
    jump(steps().length);
  } else render();
  reader.update();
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

function wikiRoute() {
  if (!location.hash.startsWith("#wiki/")) return null;
  try {
    const [project, library, raw, page, section, ...extra] =
      location.hash.slice(6).split("/").map(decodeURIComponent);
    if (!project || !library || extra.length ||
        !(raw === "draft" || (/^[1-9]\d*$/.test(raw) && Number.isSafeInteger(Number(raw))))) throw new Error();
    return { project, library, version: raw === "draft" ? raw : Number(raw), page, section };
  } catch {
    return { invalid: true };
  }
}
window.addEventListener("popstate", () => {
  if (state.data) reader.route(wikiRoute());
});

async function signIn(event) {
  event.preventDefault();
  state.token = $("token").value.trim();
  try {
    const { projects } = await api("/api/projects");
    if (!projects?.length) throw new Error("此身份没有可查看的项目");
    $("project").replaceChildren();
    for (const item of projects)
      $("project").append(new Option(label(item), item.id));
    state.libraries = new Map(projects.filter(p => p.wiki_workspace).map(p => [p.id, p.wiki_workspace]));
    const target = wikiRoute();
    if (target && !target.invalid && state.libraries.get(target.project) === target.library)
      $("project").value = target.project;
    state.project = $("project").value;
    await refresh({ loadNames: true });
    $("token").value = "";
    $("login").hidden = true;
    $("tools").hidden = false;
    reader.show();
    notice("");
    if (target) reader.route(target);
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
  const runs = new Map(all("runs").map((r) => [r.id, r]));
  const batchNumber = new Map(all("batches").map((b, i) => [b.id, i + 1]));
  index.knowledge = new Map();
  index.pageTitles = new Map(all("knowledge_pages").map((p) =>
    [[p.library, p.version, p.node_id].join("/"), p.title]));
  index.noops = new Map();
  index.eventRuns = new Map();
  for (const receipt of receipts.values()) {
    for (const d of receipt.dispositions || []) {
      if (runs.get(receipt.run_id)?.wiki && d.noop) index.noops.set(d.message_id, d.noop);
      else index.noops.delete(d.message_id);
    }
    for (const init of receipt.initializations || [])
      index.eventRuns.set(init.event_id, receipt.run_id);
    for (const action of receipt.actions || []) {
      if (action.kind === "reuse" || !action.event_id) continue;
      index.eventRuns.set(action.event_id, receipt.run_id);
      const run = runs.get(receipt.run_id);
      if (run?.wiki)
        index.knowledge.set(action.event_id, { run, action, number: batchNumber.get(run.batch_id) });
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
  if (whole) return [...(receipt?.initializations || []), ...(receipt?.actions || [])];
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
      initialize: "初始化",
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
  // Opening the review workspace renders both panes with the current cursor.
  if (!$("workspace").hidden) {
    renderTree(reveal);
    renderMessages(reveal);
  }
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
function timelineRows(taskId, scope, events = all("events")) {
  const rows = [];
  for (const event of events) {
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
function wikiLink(run, node, label) {
  const link = el("button", label, "wiki-link");
  link.type = "button";
  link.dataset.wikiRun = run.id;
  link.dataset.wikiPage = node;
  return link;
}
function knowledgeEvidence(event) {
  const item = index.knowledge.get(event.id);
  if (!item) return null;
  const { run, action, number } = item;
  const box = el("details", null, "knowledge-evidence");
  const caption = (action.kind === "create" ? "建项依据" : "分发依据") +
    " · 第 " + number + " 批 · Wiki v" + run.wiki.version;
  box.append(el("summary", caption));
  if (action.basis) box.append(el("p", action.basis));
  if (action.knowledge_gap) box.append(el("p", "待核实 · " + action.knowledge_gap, "meta"));
  const user = run.represented_user;
  const bot = run.represented_bot;
  const fields = [user && "代理 " + (user.name || user.id),
    bot && "Bot " + (bot.name || bot.id), action.delivery_period,
    "批次 " + run.batch_id, "事件 " + event.id].filter(Boolean);
  box.append(el("p", fields.join(" · "), "meta"));
  const links = el("div", null, "wiki-links");
  const domains = new Set(action.knowledge_ids || []);
  const refs = new Set(action.wiki_refs || []);
  for (const id of new Set([...refs, ...domains])) {
    const role = domains.has(id) ? (refs.has(id) ? "依据与领域" : "领域") : "依据";
    const title = index.pageTitles.get([run.wiki.library, run.wiki.version, id].join("/"));
    links.append(wikiLink(run, id, role + " · " + (title || id)));
  }
  links.append(wikiLink(run, "", "本批知识目录"));
  box.append(links);
  return box;
}

async function openWiki(run, node) {
  if (state.libraries.get(state.project) === run.wiki.library) {
    const epoch = state.projectEpoch;
    try {
      const target = await api(url("/wiki/locate"), "POST", { library: run.wiki.library, run_id: run.id });
      if (epoch !== state.projectEpoch) return;
      if (target.library !== run.wiki.library || target.version !== run.wiki.version)
        throw new Error("历史引用与本批知识版本不匹配");
      if (target.integrated) {
        for (const dlg of document.querySelectorAll("dialog[open]")) dlg.close();
        reader.route({ ...target, project: state.project, page: node, push: true });
        return;
      }
    } catch (error) {
      if (epoch === state.projectEpoch) notice(error.message, true);
      return;
    }
  }
  // Portable text releases have no verified image manifest.
  const dialog = $("wiki-dialog");
  const heading = $("wiki-heading");
  const body = el("div", null, "scroll");
  const content = $("wiki-content");
  content.replaceChildren(body);
  content.scrollTop = 0;
  heading.textContent = "Wiki · " + run.wiki.library + " · v" + run.wiki.version;
  if (!dialog.open) dialog.showModal();
  const base = url("/runs/" + encodeURIComponent(run.id) + "/wiki/" + encodeURIComponent(node || "$directory"));
  const more = button("继续读取", () => read(more.dataset.offset), "link");
  const text = node && el("pre");
  if (node) body.append(wikiLink(run, "", "返回本批知识目录"), text);
  body.append(more);
  async function read(offset) {
    more.disabled = true;
    more.textContent = "正在读取…";
    more.dataset.offset = offset;
    try {
      const data = await api(base + "/" + offset);
      if (!body.isConnected || !dialog.open) return;
      if (data.version !== run.wiki.version || data.library !== run.wiki.library)
        throw new Error("发布版本与本次分发不符");
      if (node) {
        if (data.page.id !== node) throw new Error("知识条目不符");
        heading.textContent = data.page.title + " · v" + data.version;
        text.append(document.createTextNode(data.page.body));
      } else {
        for (const page of data.nodes)
          more.before(wikiLink(run, page.id, [page.title, ...page.aliases].join(" · ")));
      }
      if (data.next_offset == null) more.remove();
      else {
        more.dataset.offset = data.next_offset;
        more.textContent = node ? "继续读取正文" : "更多条目";
      }
    } catch (e) {
      more.textContent = "重试 · " + e.message;
    } finally {
      more.disabled = false;
    }
  }
  await read(0);
}
$("wiki-close").onclick = () => $("wiki-dialog").close();
$("wiki-dialog").addEventListener("close", () => {
  $("wiki-heading").replaceChildren();
  $("wiki-content").replaceChildren();
});
document.addEventListener("click", (e) => {
  const b = e.target.closest("button[data-wiki-run]");
  if (!b) return;
  const run = byId("runs", b.dataset.wikiRun);
  if (run?.wiki) openWiki(run, b.dataset.wikiPage);
});

function timelineCard(row, sessions) {
  const { event, message, time } = row;
  const card = el("div", null, "history timeline-entry");
  card.dataset.event = event.id;
  const header = el("div", null, "bubble-head");
  if (event.origin === "dispatch" && event.kind === "initialize") {
    header.append(el("b", "父任务初始化"), el("small", date(time)));
    card.append(header, el("p", event.body), linkTask(event.child_task_id, state.dialogTime));
  } else if (event.origin === "dispatch") {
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
  const basis = knowledgeEvidence(event);
  if (basis) card.append(basis);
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
    if (active.represented_user)
      runBox.append(el("p", "代理 " + (active.represented_user.name || active.represented_user.id)));
    if (active.wiki) runBox.append(wikiLink(active, "", "本批知识目录 · v" + active.wiki.version));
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
  const requestEpoch = state.projectEpoch;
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
  if (requestEpoch !== state.projectEpoch) return;
  const result = await api(url(suffix), "POST", data);
  if (requestEpoch !== state.projectEpoch) return;
  if (storageKey) sessionStorage.removeItem(storageKey);
  if (result.run_id) state.run = result.run_id;
  notice(
    "已保存 · " + (result.run_id || result.event_id || result.id || "完成"),
  );
}
$("action-form").onsubmit = async (event) => {
  event.preventDefault();
  const epoch = state.projectEpoch;
  $("submit").disabled = true;
  try {
    await submitAction(Object.fromEntries(new FormData(event.currentTarget)));
    if (epoch !== state.projectEpoch) return;
    $("dialog").close();
    await refresh();
  } catch (err) {
    if (epoch !== state.projectEpoch) return;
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
  reader.clear();
  submitAction = null;
  notice("");
  ++state.projectEpoch;
  state.dispatcher = null;
  state.snapshotRevision = null;
  state.dispatcherBusy = false;
  state.awaitingStep = false;
  renderDispatcher();
  state.data = null;
  for (const key of Object.keys(index)) delete index[key];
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
  for (const id of ["task-dialog", "message-dialog", "notes-dialog", "rewrite-dialog", "wiki-dialog", "dialog", "debug-dialog"])
    if ($(id).open) $(id).close();
}
$("exit").onclick = () => {
  if (!reader.leaveWiki()) return;
  state.clock++;
  state.token = "";
  state.libraries.clear();
  resetView();
  $("workspace").hidden = true;
  $("tools").hidden = true;
  $("login").hidden = false;
  $("project").replaceChildren();
  state.project = "";
  notice("");
};
$("project").onchange = () => {
  const inWiki = !$("project-wiki").hidden && !$("daily").hidden;
  if (!reader.leaveWiki()) {
    $("project").value = state.project;
    return;
  }
  state.project = $("project").value;
  resetView();
  const epoch = state.projectEpoch;
  refresh({ loadNames: true }).then(() => {
    if (epoch === state.projectEpoch && inWiki && state.libraries.has(state.project))
      reader.route({ project: state.project, library: state.libraries.get(state.project) });
  }).catch((e) => {
    if (epoch === state.projectEpoch) notice(e.message, true);
  });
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
    !state.data || !$("daily").hidden ||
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

// The task reader and the historical review UI have independent navigation state.
const reader = (() => {
  const mobile = matchMedia("(max-width:760px)");
  const html = (s) =>
    String(s ?? "").replace(
      /[&<>"']/g,
      (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c],
    );
  const icons = {
    turn: "M4 4v10h16m-5-5 5 5-5 5",
    down: "m6 9 6 6 6-6",
    up: "m6 15 6-6 6 6",
    right: "m9 6 6 6-6 6",
    left: "m15 6-6 6 6 6",
    arrow: "M3 12h17m-6-6 6 6-6 6",
    back: "M21 12H4m6 6-6-6 6-6",
    close: "m5 5 14 14M5 19 19 5",
    check: "m4 12 5 5L20 6",
    more: "M4 12h.1M12 12h.1M20 12h.1",
    copy: "M8 8h12v13H8z M4 16H3V3h12v1",
    expand: "M4 10V4h6m4 0h6v6M4 14v6h6m4 0h6v-6",
    shrink: "M4 10h6V4m4 0v6h6M4 14h6v6m4 0v-6h6",
    fold: "M6 3l6 6 6-6M6 21l6-6 6 6",
    unfold: "M6 9l6-6 6 6M6 15l6 6 6-6",
    chat: "M3 4h18v13H9l-5 4v-4H3z M7 10h10",
    file: "M5 3h10l4 4v14H5zM8 11h8m-8 4h6",
    review: "M4 4v16M20 4v16M8 5l9 7-9 7z",
    note: "M4 3h16v13l-5 5H4zM14 20v-5h5M8 8h8m-8 4h4",
    edit: "m4 16 12-12 4 4L8 20l-5 1zM13 7l4 4",

    folder: "M3 5h7l2 2h9v13H3z",
  };
  const icon = (k) =>
    `<svg viewBox="0 0 24 24" aria-hidden="true">${k === "find" ? '<circle cx="10.5" cy="10.5" r="6.8"/><path d="m16 16 5 5"/>' : k === "brand" ? Array.from({ length: 10 }, (_, i) => `<path d="M12 0v10.25" transform="rotate(${i * 36} 12 12)"/>`).join("") : `<path d="${icons[k]}" ${k === "more" ? 'stroke-width="3.1"' : ""}/>`}</svg>`;
  const btn = (action, label, css = "", attributes = "") =>
    `<button type="button" data-act="${html(action)}" class="${css}" ${attributes}>${label}</button>`;
  const ib = (act, glyph, name, cls = "") =>
    btn(act, icon(glyph), "icon " + cls, `title="${name}" aria-label="${name}"`);
  const tab = (a, title, n, current) =>
    btn(
      a,
      title + (n !== null ? `<span class="mono">${n}</span>` : ""),
      "tab",
      `aria-pressed="${current}"`,
    );
  const mono = (s) => `<span class="mono">${html(s)}</span>`;
  const label = {
    subtask: "创建子任务",
    dispatch: "消息记录",
    initialize: "父任务初始化",
    message: "飞书摘录",
    rewrite: "拆分改写",
    work: "工作记录",
    correction: "人工更正",
  };
  let today, yesterday;
  const day = (t) =>
    !t
      ? ""
      : t.startsWith(today)
        ? "今天"
        : t.startsWith(yesterday)
          ? "昨天"
          : t.slice(0, 4) !== today.slice(0, 4)
            ? t.slice(0, 10)
            : t.slice(5, 10).replace("-", "/");
  const full = (t) => (t ? day(t) + " " + t.slice(11, 16) : "");
  const stamp = (t) => (t ? (day(t) === "今天" ? t.slice(11, 16) : day(t)) : "—");
  const source = (e) => !!e?.message;

  let project,
    s,
    menuTrigger = null,
    modalTrigger = null,
    toastTimer,
    searchFilter = "",
    activeHit = -1;
  const dateFmt = new Intl.DateTimeFormat("sv-SE", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  });
  function when(value) {
    const d = value instanceof Date ? value : timestamp(value);
    return d ? dateFmt.format(d) : "";
  }
  const roomKey = (m) => JSON.stringify([m.platform || "", m.identity, m.chat_id]);
  const personKey = (m) => JSON.stringify([m.identity, m.chat_id, m.sender]);
  function indexBy(items, fn) {
    const result = new Map();
    for (const item of items) {
      const key = fn(item);
      if (!result.has(key)) result.set(key, []);
      result.get(key).push(item);
    }
    return result;
  }
  // Rank the ledger writes, independently of the timestamps in the reading pane.
  // Keep both sides of a reassignment active even if the old event is now hidden.
  function rankTasks(snapshot, tasks, map, descendants, byId) {
    function mark(id, value, reason) {
      const t = map.get(id);
      const ms = timestamp(value)?.getTime();
      if (!t || !ms || ms < t.own) return;
      t.own = ms;
      t.activity = reason;
    }
    for (const t of tasks) {
      t.own = 0;
      t.activity = "";
      for (const link of t.agent_sources || []) mark(t.id, link.created, "关联会话");
    }
    // History is in ledger order. Moving a child also changes its former branch.
    const parents = new Map();
    for (const row of snapshot.task_history || []) {
      const before = parents.get(row.task_id);
      if (before && before !== row.parent_id) mark(before, row.created, "移出子任务");
      parents.set(row.task_id, row.parent_id);
      mark(row.task_id, row.created, row.version === 1 ? "创建任务" : "任务变更");
    }
    for (const e of snapshot.events || []) {
      const prior = index.events.get(e.supersedes);
      if (prior && prior.task_id !== e.task_id) mark(prior.task_id, e.created, "移出记录");
      mark(e.task_id, e.created, prior ? "更正归属" : label[e.origin] || "任务变更");
    }
    for (const note of snapshot.notes || []) {
      const { kind, target_id: id, created } = note;
      if (kind === "task") mark(id, created, "任务备注");
      if (kind === "event") mark(index.events.get(id)?.task_id, created, "事件备注");
      if (kind === "message") {
        for (const row of byId.get(id)?.entries || []) mark(row.owner, created, "原文备注");
      }
    }
    function rank(nodes) {
      for (const t of nodes) {
        const children = descendants.get(t.id) || [];
        rank(children);
        const newest = children[0]?.recent > t.own ? children[0] : t;
        t.recent = newest === t ? t.own : newest.recent;
        t.recentBy = newest === t ? t.id : newest.recentBy;
        t.activity = newest.activity;
      }
      // Equal timestamps (e.g. a batch) retain their original ledger order.
      nodes.sort((a, b) => b.recent - a.recent);
    }
    const roots = descendants.get(null) || [];
    rank(roots);
    return roots[0]?.recentBy;
  }

  function start(p) {
    // All joins use IDs from this project's snapshot. Original messages exist independently of tasks.
    const people = state.displayNames;
    const messages = (p.messages || [])
      .map((m) => ({
        ...m,
        by: people.get(personKey(m)) || m.sender || "未知发送者",
        time: when(clockValue(m)),
        ms: clockValue(m)?.getTime() || 0,
        entries: [],
      }))
      .sort((a, b) => b.ms - a.ms || b.seq - a.seq);
    const byId = new Map(messages.map((m) => [m.id, m]));
    const rooms = new Map();
    for (const [key, items] of indexBy(messages, roomKey)) {
      const m = items[0],
        id = String(m.chat_id || "未知来源"),
        short = id.length > 10 ? id.slice(-4).toUpperCase() : id;
      const threads = [...indexBy(items, topicKey)]
        .filter(([, rows]) => rows.some((m) => m.topic_id))
        .map(([tid, lines]) => {
          const topic = lines.find((m) => m.topic_id).topic_id;
          const root = lines.find((x) => x.id === topic || x.platform_id === topic) || lines.at(-1);
          return {
            tid,
            lines: lines.slice().reverse(),
            heading: (root.text || topic).replace(/\s+/g, " ").slice(0, 30),
          };
        });
      const room = { key, id, short, identity: m.identity, items, threads, index: rooms.size + 1 };
      room.threadIndex = new Map(threads.map((thread, i) => [thread.tid, i + 1]));
      rooms.set(room.index, room);
      for (const item of items) item.room = room;
    }
    const aliases = indexBy(rooms.values(), (room) => room.short);
    for (const room of rooms.values()) {
      const collision = aliases.get(room.short).length > 1;
      room.title = collision ? room.id + " · " + room.identity : room.short;
    }

    const tasks = (p.tasks || []).map((t) => ({
      ...t,
      parent: t.parent_id,
      sessions: (t.agent_sources || []).map((a) => ({
        agent: a.source_agent,
        id: a.session_id,
        by: a.actor,
        time: when(a.created),
      })),
    }));
    const map = new Map(tasks.map((t) => [t.id, t]));
    const descendants = indexBy(tasks, (t) => (map.has(t.parent) ? t.parent : null));
    for (const t of tasks) if (!map.has(t.parent)) t.parent = null;
    const grouped = indexBy(p.events || [], (e) => e.task_id);
    const eventIndex = new Map();
    for (const task of tasks) {
      // Use the same visible rows and clocks as replay, in chronological order.
      task.events = timelineRows(task.id, null, grouped.get(task.id) || []).reverse().map(
        ({ event, message, time }) => {
          const m = byId.get(message?.id);
          const parts = m ? messageFragments(event.id, m.id) : [];
          const row = {
            owner: task.id,
            key: encodeURIComponent(JSON.stringify([event.id, m?.id])),
            type: event.origin === "dispatch" && event.kind === "initialize" ? "initialize"
              : m ? (parts.some((a) => a.mode === "rewrite") ? "rewrite" : "message") : event.origin,
            by: m ? m.by : event.actor || "未知记录者",
            time: when(time),
            text: m
              ? parts.length
                ? parts.map((a) => a.text).join("\n")
                : m.text
              : event.body || "未找到原文",
            message: m,
            original: m?.text,
            registered: when(event.created),
            parts,
            event,
          };
          const ids = m
            ? [m.id]
            : new Set([
                ...(index.eventSources.get(event.id) || []),
                ...(event.evidence || [])
                  .filter((item) => item.kind === "message")
                  .map((item) => item.ref),
              ]);
          for (const id of ids) byId.get(id)?.entries.push(row);
          eventIndex.set(row.key, row);
          return row;
        },
      );
    }
    const latest = rankTasks(p, tasks, map, descendants, byId);
    return {
      task: latest,
      facets: taskFacets(tasks),
      facet: "tree",
      facetKey: null,
      map,
      tasks,
      descendants,
      messages,
      rooms,
      byId,
      eventIndex,
      folded: new Set(),
      open: new Set(),
      tab: "events",
      overview: false,
      wide: false,
      list: true,
      view: "tasks",
      treeY: 0,
      scroll: new Map(),
      channel: 0,
      topics: new Map(),
      positions: new Map(),
      windows: new Map(),
      feedFocus: null,
      from: null,
    };
  }

  const daily = $("daily");
  const current = () => s.map.get(s.task);
  const kids = (t) => s.descendants.get(t.id) || [];
  const roots = () => s.descendants.get(null) || [];
  const parents = () => s.tasks.filter((t) => kids(t).length);
  const latestEvent = (t) => t.events.at(-1);
  const eventOf = (key) => s.eventIndex.get(key);
  function clear() {
    dropWiki();
    unbindFlow();
    dismiss();
    hideMenu();
    clearTimeout(toastTimer);
    for (const id of [
      "reader",
      "mast",
      "treeHead",
      "task-facets",
      "outline",
      "inbox",
      "channels",
      "pop",
      "sheet",
      "toast",
    ])
      $(id).replaceChildren();
    s = project = null;
    document.querySelector(".mast").hidden = false;
    daily.hidden = true;
  }
  function show() {
    if (!s) return;
    $("workspace").hidden = true;
    document.querySelector(".mast").hidden = true;
    daily.hidden = false;
    notice("");
    draw();
  }
  function openReview(id) {
    remember();
    unbindFlow();
    dismiss();
    hideMenu();
    daily.hidden = true;
    document.querySelector(".mast").hidden = false;
    $("workspace").hidden = false;
    render(true);
    if (id) openMessage(id);
    else $("back-reader").focus();
  }
  // A reading position identifies a row and its pixel offset. The end is a live
  // position: when already there, follow arriving rows rather than restoring pixels.
  let flow = null;
  const pageSize = 100;
  const atEnd = (box) => box.scrollHeight - box.clientHeight - box.scrollTop <= 6;
  const paperKey = () => JSON.stringify([s.task, s.tab]);
  const serial = (item) => item.event?.seq ?? item.seq ?? 0;

  // The visible rows are in vertical order. Avoid walking the entire history
  // on every scroll or while dragging the divider.
  function readingAnchor(box, rows) {
    const top = box.getBoundingClientRect().top;
    let lo = 0, hi = rows.length;
    while (lo < hi) {
      const mid = (lo + hi) >>> 1;
      if (rows[mid].getBoundingClientRect().bottom > top) hi = mid;
      else lo = mid + 1;
    }
    const row = rows[lo];
    return row && { id: row.id, y: row.getBoundingClientRect().top - top };
  }

  function rememberFlow() {
    if (!flow) return;
    const { box, positions, key, rows, lastPage, highest, width, height } = flow;
    // A resize may dispatch scroll before ResizeObserver runs. Keep the old
    // anchor until the new layout has been applied.
    if (!height || height !== box.clientHeight || width !== box.clientWidth) return;
    const end = lastPage && atEnd(box);
    if (end) {
      flow.seen = highest;
      flow.button?.remove();
      flow.button = null;
    }
    positions.set(key, {
      end, top: box.scrollTop,
      anchor: end ? null : readingAnchor(box, rows),
      seen: flow.seen,
    });
  }

  function unbindFlow() {
    if (!flow) return;
    flow.observer.disconnect();
    flow.box.removeEventListener("scroll", rememberFlow);
    flow.button?.remove();
    flow = null;
  }

  function bindFlow(box, items, lastPage = true) {
    unbindFlow();
    const feed = box.id === "feed";
    const positions = feed ? s.positions : s.scroll;
    const key = feed ? positionKey() : paperKey();
    const rows = box.querySelectorAll(feed ? ".post" : ".entry");
    const saved = positions.get(key);
    const highest = items.reduce((n, item) => Math.max(n, serial(item)), 0);
    const follow = lastPage && (!saved || saved.end);
    const seen = follow ? highest : saved?.seen ?? highest;
    const pending = items.filter((item) => serial(item) > seen).length;
    flow = { box, positions, key, rows, lastPage, highest, seen };
    if (pending || !lastPage) {
      const text = pending ? pending + " 条新记录" : "回到最新";
      box.insertAdjacentHTML("afterend", btn("latest", icon("down") + text, "to-latest"));
      flow.button = box.nextElementSibling;
    }
    function place() {
      if (flow?.box !== box || !box.clientHeight) return;
      if (flow.width === box.clientWidth && flow.height === box.clientHeight) return;
      flow.width = box.clientWidth;
      flow.height = box.clientHeight;
      const position = positions.get(key);
      if (lastPage && (!position || position.end)) box.scrollTop = box.scrollHeight;
      else {
        box.scrollTop = position?.top || 0;
        restore(box, position?.anchor);
      }
      rememberFlow();
    }
    place();
    box.addEventListener("scroll", rememberFlow, { passive: true });
    flow.observer = new ResizeObserver(place);
    flow.observer.observe(box);
  }

  function toLatest() {
    if (!flow) return;
    if (!flow.lastPage) {
      s.positions.delete(positionKey());
      s.windows.delete(positionKey());
      s.feedFocus = null;
      drawMessages();
    } else {
      flow.box.scrollTop = flow.box.scrollHeight;
      rememberFlow();
    }
  }

  // The snapshot is already available. Keep initial DOM size bounded, including
  // jumps to distant search results. Retain the window by ID when a feed grows.
  function feedWindow(list, key, target) {
    const saved = s.positions.get(key);
    const prev = s.windows.get(key);
    let end = list.length;
    let start = Math.max(0, end - pageSize);
    if (target != null) {
      const hit = list.findIndex((m) => m.id === target);
      if (hit >= 0) {
        start = Math.max(0, Math.min(start, hit - Math.floor(pageSize / 2)));
        end = Math.min(list.length, start + pageSize);
      }
      s.positions.delete(key);
    } else if (prev && list.length > pageSize) {
      const i = list.findIndex((m) => m.id === prev.first);
      const j = prev.last == null ? -1 : list.findIndex((m) => m.id === prev.last);
      if (j >= 0) end = j + 1;
      start = !saved?.end && i >= 0 && i < end ? i : Math.max(0, end - prev.size);
      if (prev.more) start = Math.max(0, start - pageSize);
      if (prev.newer) end = Math.min(list.length, end + pageSize);
    }
    s.windows.set(key, {
      first: list[start]?.id,
      last: end < list.length ? list[end - 1]?.id : null,
      size: Math.max(pageSize, end - start),
    });
    return { start, end };
  }

  // Align by stable row ID, including when the first loaded message is visible.
  function anchor(box, selector) {
    if (!box?.clientHeight) return null;
    const top = box.getBoundingClientRect().top;
    for (const node of box.querySelectorAll(selector)) {
      const rect = node.getBoundingClientRect();
      if (rect.bottom > top) return { id: node.id, y: rect.top - top };
    }
  }
  function restore(box, item) {
    if (!item || !box) return;
    const node = $(item.id);
    if (node && box.contains(node))
      box.scrollTop += node.getBoundingClientRect().top - box.getBoundingClientRect().top - item.y;
  }
  function update() {
    const next = start(state.data);
    const reading = s && !daily.hidden;
    const focus = reading && document.activeElement.dataset.act;
    let treePosition;
    if (reading) {
      remember();
      if ($("outline").scrollTop) treePosition = anchor($("outline"), "[id]");
    }
    if (s && project.id === state.project) {
      for (const key of [
        "folded",
        "open",
        "tab",
        "overview",
        "wide",
        "list",
        "view",
        "treeY",
        "facet",
        "facetKey",
        "scroll",
        "positions",
        "sourceY",
        "feedFocus",
        "from",
        "windows",
      ])
        next[key] = s[key];
      if (next.map.has(s.task)) next.task = s.task;
      else {
        next.tab = "events";
        next.list = true;
        next.wide = false;
      }
      const previous = new Map([...s.rooms.values()].map((r) => [r.key, r]));
      for (const r of next.rooms.values()) {
        const old = previous.get(r.key);
        if (!old) continue;
        if (s.channel === old.index) next.channel = r.index;
        const topic = old.threads[s.topics.get(old.index) - 1];
        if (topic) next.topics.set(r.index, r.threads.findIndex((t) => t.tid === topic.tid) + 1);
      }
    }
    setupTree(next);
    s = next;
    project = { id: state.project, name: $("project").selectedOptions[0]?.text };
    today = when(Date.now()).slice(0, 10);
    yesterday = when(Date.now() - 86400000).slice(0, 10);
    if ($("login").hidden && $("workspace").hidden) {
      const menuAction = menuTrigger?.dataset.act;
      hideMenu();
      show();
      restore($("outline"), treePosition);
      if (menuAction) daily.querySelector('[data-act="' + escId(menuAction) + '"]')?.click();
      if ($("sheet").open && $("query")) hits();
      if (focus)
        daily.querySelector('[data-act="' + escId(focus) + '"]')?.focus({ preventScroll: true });
    }
  }
  const escId = (x) => CSS.escape(String(x));
  function toast(message) {
    $("toast").textContent = message;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => ($("toast").textContent = ""), 2300);
  }
  function header() {
    $("mast").innerHTML = `<div class="brand">${icon("brand")}Daisy</div><span class="slash">/</span>
    ${btn("project", html(project.name) + icon("down"), "flat project", 'aria-haspopup="true" aria-label="切换项目，当前为' + html(project.name) + '"')}
    <nav id="nav" aria-label="工作台视图">
      ${tab("view:tasks", "任务", null, s.view === "tasks")}${tab("view:messages", "消息", null, s.view === "messages")}
      ${state.libraries.has(project.id) ? tab("view:wiki", "知识库", null, s.view === "wiki") : ""}
    </nav>
    <span class="fill"></span>
    ${s.view === "wiki" ? "" : btn("find", icon("find") + "<span>搜索</span><kbd>Ctrl K</kbd>", "flat find", 'aria-label="搜索任务和原文" aria-keyshortcuts="Control+k Meta+k"')}
    ${ib("tools", "more", "更多工具", "more")}`;
  }
  function draw(target) {
    header();
    for (const [id, v] of [
      ["board", "tasks"],
      ["mailbox", "messages"],
      ["project-wiki", "wiki"],
    ])
      $(id).hidden = s.view !== v;
    if (s.view === "wiki") {
      if (!$("project-wiki").firstChild) mountWiki();
      return;
    }
    if ($("project-wiki").firstChild) dropWiki();
    if (s.view === "messages") drawMessages(target);
    else {
      drawTree();
      drawReader();
    }
  }
  function remember() {
    rememberFlow();
    if (s.view === "messages" && $("feed")) {
      s.sourceY = $("sourceList")?.scrollTop || 0;
    }
    if (s.view !== "tasks") return;
    if ($("outline").offsetHeight) s.treeY = $("outline").scrollTop;
    if (!flow && $("paper")?.offsetHeight) s.scroll.set(paperKey(), { top: $("paper").scrollTop });
  }
  function setLayout() {
    $("board").className = [
      s.overview ? "overview" : s.wide ? "wide" : "",
      s.list ? "mobile-list" : "",
    ].join(" ");
  }
  // At rest show the roots and their children, plus the path to the initial selection.
  // A refresh must not reopen a branch that the reader deliberately collapsed.
  function setupTree(next) {
    next.treePreview = next.descendants.has(s?.treePreview) ? s.treePreview : null;
    for (const t of next.tasks) {
      if (!next.descendants.has(t.id) || s?.descendants.has(t.id)) continue;
      if (t.parent) next.folded.add(t.id);
    }
    if (!s) {
      for (const id of taskPath(next, next.task)) next.folded.delete(id);
    }
  }

  function taskPath(view, id) {
    const path = new Set();
    for (let t = view.map.get(id); t && !path.has(t.id); t = view.map.get(t.parent))
      path.add(t.id);
    return path;
  }

  // Selecting a parent shows just its direct children. Do not touch other branches.
  // Arrow-key browsing walks the visible rows without changing their expansion.
  function prepareTree(id, browsing) {
    if (browsing) return;
    s.treePreview = null;
    const selected = s.map.get(id);
    for (const ancestor of taskPath(s, id)) s.folded.delete(ancestor);
    if (kids(selected).length) {
      const stack = [...kids(selected)], seen = new Set([id]);
      while (stack.length) {
        const child = stack.pop();
        if (!kids(child).length || seen.has(child.id)) continue;
        seen.add(child.id);
        s.folded.add(child.id);
        stack.push(...kids(child));
      }
    }
  }

  const expanded = (t) => kids(t).length && !s.folded.has(t.id);
  // Compress a single open chain. Never hide an open sibling or the selected
  // branch. The deepest open task and its children stay as regular task rows.
  function compactChain(t, selection) {
    const chain = [];
    while (expanded(t)) {
      const next = kids(t).filter(expanded);
      if (!next.length) break;
      chain.push(t);
      if (next.length > 1 || kids(t).some((k) => k !== next[0] && selection.has(k.id))) break;
      t = next[0];
    }
    return chain.length > 1 ? chain : null;
  }

  function treeActivityHint(t) {
    const source = s.map.get(t.recentBy);
    const own = t.own ? when(new Date(t.own)) : "暂无记录";
    if (!source || source === t) return ["自身更新 " + own, t.activity].filter(Boolean).join(" · ");
    return `自身更新 ${own} · 分支更新 ${when(new Date(t.recent))} · ${source.title} · ${t.activity}`;
  }
  const treeStamp = (t) =>
    `<span class="stamp" title="${html(treeActivityHint(t))}">${stamp(t.recent ? when(new Date(t.recent)) : "")}</span>`;

  function taskButton(t, isPath) {
    const selected = !s.overview && s.task === t.id;
    const attrs = `id="node-${html(t.id)}" aria-pressed="${selected}"`;
    if (isPath)
      return btn("pick:" + t.id, html(t.title), "ancestor" + (selected ? " chosen" : ""),
        attrs + ` title="${html(t.title + " · " + treeActivityHint(t))}"`);
    const count = kids(t).length;
    const name = `<span class="name">${html(t.title)}${count ? mono(count) : ""}</span>`;
    const e = latestEvent(t);
    const kind = e ? `<span class="source-type">${html(label[e.type] || "工作记录")}</span>` : "";
    const peek = `<span class="peek">${kind}${html(e?.text?.slice(0, 180) || "暂无记录")}</span>`;
    return btn("pick:" + t.id, name + peek + treeStamp(t), "task-pick" + (count ? " parent" : " leaf"), attrs);
  }

  function pathRow(chain) {
    const top = chain[0];
    // Count hidden sidebar branches, not the tasks within each one.
    const others = chain.slice(0, -1).reduce((sum, t) => sum + kids(t).length - 1, 0);
    const reveal = "reveal-path:" + top.id;
    const title = 'aria-label="临时展开上级任务" title="临时展开上级任务"';
    const crumbs = [];
    let skipped = false;
    for (const t of chain) {
      if (chain.length > 3 && t !== top && t !== chain.at(-1) && t.id !== s.task) {
        if (!skipped) crumbs.push(btn(reveal, "…", "path-more", title));
        skipped = true;
      } else {
        crumbs.push(taskButton(t, true));
        skipped = false;
      }
    }
    const names = crumbs.join('<span aria-hidden="true">/</span>');
    return `<div class="task-path">
      ${btn(reveal, icon("unfold"), "tree-toggle", title)}
      <div class="ancestors">${names}</div>
      ${others ? btn(reveal, "另 " + others + " 项", "path-more", 'title="临时查看其他任务"') : ""}
      ${treeStamp(top)}</div>`;
  }

  // Both filters point to the same task objects as the outline. Only real parent links
  // contribute to task paths. A domain can occur on several events or in several editions.
  function taskFacets(tasks) {
    const facets = { delivery: new Map(), domain: new Map() };
    function add(map, key, label, task) {
      if (!map.has(key)) map.set(key, { label, tasks: new Set() });
      map.get(key).tasks.add(task);
    }
    for (const t of tasks) {
      for (const period of t.delivery_periods || []) add(facets.delivery, period, period, t);
      for (const n of t.knowledge_nodes || [])
        add(facets.domain, n.library + "/" + n.id, n.title, t);
    }
    for (const [name, map] of Object.entries(facets)) {
      if (!map.size) continue;
      const byLabel = indexBy(map.keys(), (key) => map.get(key).label);
      for (const [key, group] of map)
        if (byLabel.get(group.label).length > 1) group.label += " · " + key;
      const field = name === "domain" ? "knowledge_nodes" : "delivery_periods";
      for (const t of tasks)
        if (!t[field]?.length) add(map, "", name === "domain" ? "未关联领域" : "无明确期次", t);
    }
    return facets;
  }

  function chooseFacet(view, key) {
    remember();
    const map = s.facets[view];
    const active = map && [...map].find(([, group]) => group.tasks.has(current()));
    s.facet = view;
    s.facetKey = key ?? active?.[0] ?? map?.keys().next().value;
    const group = map?.get(s.facetKey);
    s.treeY = 0;
    if (group && !group.tasks.has(current())) {
      s.task = group.tasks.values().next().value.id;
      s.tab = "events";
    }
    if (!group && current()) prepareTree(s.task);
    drawTree();
    drawReader();
    if (key != null) $("facet-choice")?.focus({ preventScroll: true });
  }

  function drawFacets() {
    const controls = $("task-facets");
    const { delivery, domain } = s.facets;
    controls.hidden = !delivery.size && !domain.size;
    if (controls.hidden) {
      controls.replaceChildren();
      return null;
    }
    const map = s.facets[s.facet];
    const group = map?.get(s.facetKey);
    if (!group || !group.tasks.has(current())) s.facet = "tree";
    controls.innerHTML = '<div class="tabs" role="group" aria-label="任务浏览方式">' +
      tab("facet:tree", "任务树", null, s.facet === "tree") +
      (delivery.size ? tab("facet:delivery", "按交付", null, s.facet === "delivery") : "") +
      (domain.size ? tab("facet:domain", "按领域", null, s.facet === "domain") : "") + "</div>";
    if (s.facet === "tree") return null;
    const picker = el("select");
    picker.id = "facet-choice";
    picker.setAttribute("aria-label", s.facet === "domain" ? "知识领域" : "交付期次");
    for (const [key, item] of map)
      picker.add(new Option(item.label + " · " + item.tasks.size + " 项", key, false, item === group));
    controls.append(picker);
    return group;
  }

  function drawTree() {
    setLayout();
    const filtered = drawFacets();
    const groups = parents();
    const closed = groups.every((t) => s.folded.has(t.id));
    $("treeHead").innerHTML =
      `<h1>项目任务</h1><span class="num mono">${s.tasks.length}</span><span class="fill"></span>` +
      (filtered
        ? ""
        : s.treePreview
        ? btn("repack", icon("fold") + "收纳上级", "text-btn")
        : groups.length
          ? btn("fold-all", icon(closed ? "unfold" : "fold") + (closed ? "全部展开" : "全部折叠"), "text-btn")
          : "");
    if (filtered) {
      $("outline").innerHTML = [...filtered.tasks].map((t) => {
        const chosen = !s.overview && s.task === t.id;
        return `<div class="task-row facet-result${chosen ? " chosen" : ""}">${taskButton(t, false)}</div>`;
      }).join("");
      $("outline").scrollTop = s.treeY;
      return;
    }
    const selection = taskPath(s, s.task);
    function branch(t, depth, preview) {
      const full = preview || s.treePreview === t.id;
      const chain = full ? null : compactChain(t, selection);
      const base = chain ? chain.at(-1) : t;
      const row = chain ? pathRow(chain) : taskRow(t);
      if (!expanded(base)) return row;
      const children = kids(base).map((k) => branch(k, depth + 1, full)).join("");
      // Even a temporary preview or several open forks must leave room for the title.
      return row + (depth < 4 ? `<div class="task-children" role="group">${children}</div>` : children);
    }
    function taskRow(t) {
      const selected = !s.overview && s.task === t.id;
      const open = !s.folded.has(t.id);
      const handle = kids(t).length
        ? btn("fold:" + t.id, icon(open ? "down" : "right"), "tree-toggle",
          `aria-expanded="${open}" aria-label="${open ? "折叠" : "展开"}${html(t.title)}"`)
        : '<span class="tree-toggle"></span>';
      return `<div class="task-row${selected ? " chosen" : ""}">${handle}${taskButton(t, false)}</div>`;
    }
    $("outline").innerHTML = roots().map((t) => branch(t, 0, false)).join("") || '<p class="blank">暂无任务</p>';
    $("outline").scrollTop = s.treeY;
  }

  function changeTree(op, id) {
    remember();
    const target = op === "repack" ? s.treePreview : id;
    const node = $("node-" + target);
    const top = node?.getBoundingClientRect().top;
    s.treePreview = op === "reveal-path" ? id : null;
    if (op === "fold-all") {
      const groups = parents();
      s.folded = groups.every((t) => s.folded.has(t.id))
        ? new Set()
        : new Set(groups.map((t) => t.id));
    } else if (op === "fold") {
      if (s.folded.has(id)) s.folded.delete(id);
      else s.folded.add(id);
    }
    drawTree();
    const after = $("node-" + target);
    if (after && node) {
      $("outline").scrollTop += after.getBoundingClientRect().top - top;
      const dy = top - after.getBoundingClientRect().top;
      if (dy && !matchMedia("(prefers-reduced-motion: reduce)").matches) {
        after.closest(".task-row, .task-path")?.animate(
          [{ transform: `translateY(${dy}px)` }, { transform: "none" }], { duration: 160, easing: "ease-out" },
        );
      }
    }
    if (op === "reveal-path") $("treeHead").querySelector('[data-act="repack"]')?.focus({ preventScroll: true });
    if (op === "repack") after?.focus({ preventScroll: true });
  }


  function openTask(id, evKey, tabName = "events", setFocus = false, browsing = false) {
    if (!s.map.has(id)) return;
    remember();
    const changedView = s.view !== "tasks";
    if (changedView) s.from = s.view === "messages" ? "messages" : null;
    s.view = "tasks";
    s.task = id;
    s.tab = tabName;
    s.overview = false;
    s.list = false;
    prepareTree(id, browsing);
    if (evKey && source(eventOf(evKey))) s.open.add(evKey);
    if (changedView) draw();
    else {
      drawTree();
      drawReader();
    }
    const key = $("node-" + id);
    if (key && key.offsetWidth) {
      key.scrollIntoView({ block: "nearest" });
      if (setFocus) key.focus({ preventScroll: true });
    }
    if (evKey) {
      const card = $(`ev-${evKey}`);
      if (card) {
        card.scrollIntoView({ block: "nearest" });
        card.classList.add("jumped");
        setTimeout(() => card.classList.remove("jumped"), 1400);
      }
    }
  }
  function goList() {
    remember();
    s.wide = false;
    s.overview = true;
    s.list = true;
    drawTree();
    drawReader();
    const k = $("outline").querySelector('[data-act="pick:' + escId(s.task) + '"]');
    k?.scrollIntoView({ block: "nearest" });
  }
  function switchView(view) {
    if (view === s.view || (s.view === "wiki" && !leaveWiki())) return;
    remember();
    s.view = view;
    s.from = null;
    draw();
  }
  const positionKey = () =>
    JSON.stringify([activeRoom()?.key, activeRoom()?.threads[s.topics.get(s.channel) - 1]?.tid]);
  const activeRoom = () => s.rooms.get(s.channel);
  const topicOf = (m) => m.room.threadIndex.get(topicKey(m)) || 0;
  const roomLabel = (r) => (r ? "群聊 " + r.title : "全部消息");
  const roomHint = (r) => [r.identity, r.id].filter(Boolean).join(" / ");
  function changeSource(index, thread) {
    remember();
    s.channel = index;
    if (thread != null) s.topics.set(index, thread);
    s.feedFocus = null;
    drawMessages();
  }
  function locateMessage(id) {
    const m = s.byId.get(id);
    if (!m) return;
    remember();
    s.from = s.view === "tasks" ? "tasks" : null;
    s.view = "messages";
    s.channel = m.room.index;
    s.topics.set(s.channel, topicOf(m));
    s.feedFocus = m.id;
    draw(id);
    const card = $("msg-" + id);
    if (card) card.scrollIntoView({ block: "center" });
    const selected = $("sourceList").querySelector(".chosen");
    selected?.scrollIntoView({ block: "nearest" });
  }
  function post(m, room, thread) {
    const links = [...new Map(m.entries.map((e) => [e.owner, e])).values()];
    const number = topicOf(m),
      topic = m.room.threads[number - 1];
    const title = room
      ? ""
      : btn(
          "channel:" + m.room.index,
          html(roomLabel(m.room)),
          "source-link",
          `title="${html(roomHint(m.room))}"`,
        );
    const threadBtn =
      !thread && topic?.lines.length > 1
        ? btn("topic:" + m.id, icon("chat") + "查看话题 · " + topic.lines.length, "text-btn open-topic")
        : "";
    return `<article class="post${s.feedFocus === m.id ? " located" : ""}" id="msg-${html(m.id)}">
    <div class="row post-head"><strong>${html(m.by)}</strong>${title}<span class="stamp push" title="${m.time}">${full(m.time)}</span></div>
    <p class="entry-text">${html(m.text || "（无文本）")}</p>
    ${index.noops.has(m.id) ? `<details class="knowledge-evidence"><summary>本批略过 · 查看理由</summary><p>${html(index.noops.get(m.id))}</p></details>` : ""}
    <div class="post-links">${links.map((e) => btn("jump:" + e.key, icon("turn") + html(s.map.get(e.owner).title), "text-btn related")).join("")}${threadBtn}</div>
  </article>`;
  }
  function drawMessages(target) {
    unbindFlow();
    const room = activeRoom(),
      topics = room?.threads || [],
      n = s.topics.get(s.channel) || 0;
    const thread = topics[n - 1],
      list = thread?.lines || (room?.items || s.messages).slice().reverse();
    const rooms = [...s.rooms.values()];
    const { start, end } = feedWindow(list, positionKey(), target);
    $("channels").innerHTML = `<div class="sources-head"><h1>消息来源</h1></div>
    <nav id="sourceList" class="scroller" aria-label="按群筛选">
    ${btn("channel:0", icon("chat") + "全部消息" + mono(s.messages.length), "all-sources" + (room ? "" : " chosen"), `aria-pressed="${!room}"`)}
    <h3>飞书群聊　${rooms.length}</h3>
    ${rooms
      .map((r) => {
        const m = r.items[0];
        return btn(
          "channel:" + r.index,
          `<span class="row"><strong>${html(roomLabel(r))}</strong>${mono(r.items.length)}</span>
        <span class="preview-line">${html(m.by)}　${html(m.text || "（无文本）")}</span>`,
          "room" + (room === r ? " chosen" : ""),
          `title="${html(roomHint(r))}" aria-pressed="${r === room}"`,
        );
      })
      .join("")}</nav>`;
    $("sourceList").scrollTop = s.sourceY || 0;
    const selectSource = `<label class="choose-source mobile">来源<select id="roomPicker" aria-label="切换消息来源">${[null, ...rooms].map((r) => `<option value="${r?.index || 0}" ${(r?.index || 0) === s.channel ? "selected" : ""}>${html(roomLabel(r))}</option>`).join("")}</select>${icon("down")}</label>`;
    const selectTopic = topics.length
      ? `<label class="choose-topic ${thread ? "filtered" : ""}"><select aria-label="选择话题" id="topicPicker">
    <option value="0">全部话题</option>${topics.map((t, i) => `<option value="${i + 1}" ${n === i + 1 ? "selected" : ""}>${html(t.heading)}　(${t.lines.length})</option>`).join("")}
    </select>${icon("down")}</label>`
      : "";
    $("inbox").innerHTML = `<div class="inbox-head">
    <div class="inbox-title row"><h1 class="desktop" ${room ? 'title="' + html(roomHint(room)) + '"' : ""}>${html(roomLabel(room))}</h1>
      ${selectSource}
      ${s.from === "tasks" ? btn("view:tasks", icon("back") + "返回任务", "text-btn push") : ""}
    </div>
    <div class="row feed-options"><span class="meta">${list.length} 条原文</span>${room ? `<span class="desktop meta group-code">${html(room.id)}</span>` : ""}${selectTopic}
      ${thread ? btn("alltopics", icon("close"), "icon", 'aria-label="退出当前话题" title="退出当前话题"') : ""}
    </div></div>
    <div id="feed" class="scroller" aria-label="消息原文">
      ${start ? btn("more", "查看更早的消息", "flat load") : ""}
      ${list.slice(start, end).map((m) => post(m, room, thread)).join("") || '<p class="blank">暂无消息记录</p>'}
      ${end < list.length ? btn("newer", "查看后续消息", "flat load") : ""}
    </div>`;
    bindFlow($("feed"), list, end === list.length);
  }
  function showOriginal(e) {
    const chars = Array.from(e.original || e.text || "");
    let pos = 0,
      output = "";
    for (const part of e.parts || []) {
      const a = part.original_start ?? part.start,
        b = part.original_end ?? part.end;
      if (!Number.isInteger(a) || a < pos || !Number.isInteger(b) || b <= a || b > chars.length)
        continue;
      output +=
        html(chars.slice(pos, a).join("")) + "<mark>" + html(chars.slice(a, b).join("")) + "</mark>";
      pos = b;
    }
    return output + html(chars.slice(pos).join(""));
  }

  function evidence(e) {
    const links = new Map((index.eventSources.get(e.event.id) || []).map((id) => [id, "引用原文"]));
    const other = [];
    for (const item of e.event.evidence || []) {
      const title = item.label || item.kind;
      if (item.kind === "message") links.set(item.ref, title);
      else other.push(`<p class="meta">${html(title)}　${mono(item.ref)}</p>`);
    }
    for (const [id, title] of links) {
      const m = s.byId.get(id);
      other.push(
        m
          ? btn("locate:" + id, html(title + " · " + m.by) + icon("arrow"), "text-btn related")
          : mono(id),
      );
    }
    return other.join("");
  }
  function entry(e) {
    const isMsg = source(e),
      open = s.open.has(e.key);
    const glyph = {
      dispatch: "chat",
      initialize: "file",
      subtask: "file",
      message: "chat",
      rewrite: "edit",
      work: "file",
      correction: "edit",
    }[e.type];
    return `<article class="entry" id="ev-${e.key}">
    <div class="date" title="${e.time}">${day(e.time)}<span class="stamp">${e.time.slice(11)}</span></div>
    <div>
      <div class="byline"><strong>${html(e.by)}</strong><span class="kind">${icon(glyph)}${html([label[e.type] || "工作记录", !isMsg && e.type !== "initialize" && e.event.kind].filter(Boolean).join(" · "))}</span>${isMsg ? btn("locate:" + e.message.id, html(roomLabel(e.message.room)), "event-room", `title="在消息中查看 · ${html(roomHint(e.message.room))}"`) : ""}
      <span class="date-mini muted">${full(e.time)}</span><div class="entry-actions">
      ${isMsg ? btn("source:" + e.key, (open ? "收起原文" : "查看原文") + icon(open ? "up" : "down"), "text-btn", `aria-expanded="${open}" aria-controls="src-${e.key}"`) : ""}
      </div></div>
      <p class="entry-text">${html(e.text || "（无文本）")}</p>
      ${isMsg && e.registered && e.time !== e.registered ? `<p class="meta registered">登记于 ${e.registered}</p>` : ""}
      ${e.event.supersedes ? `<p class="meta">更正自 ${html(e.event.supersedes)}</p>` : ""}
      ${e.type === "initialize" && s.map.has(e.event.child_task_id)
        ? btn("pick:" + e.event.child_task_id, "查看触发初始化的子任务" + icon("arrow"), "text-btn") : ""}
      ${knowledgeEvidence(e.event)?.outerHTML || ""}
      ${isMsg ? "" : evidence(e)}
      ${
        isMsg
          ? `<div class="source" id="src-${e.key}" ${open ? "" : "hidden"}><div class="meta">${html(roomLabel(e.message.room))}　·　${html(e.by)}　 ${e.time}</div>
      <p>${showOriginal(e)}</p>
      <div class="source-actions row">${btn("locate:" + e.message.id, "在消息中查看" + icon("arrow"), "text-btn")}${btn("review:" + e.message.id, "复核归属", "text-btn muted")}</div></div>`
          : ""
      }
    </div></article>`;
  }
  function childrenHtml(t) {
    const rows = kids(t);
    return rows.length
      ? `<section><h3>下级任务　${rows.length}</h3>${rows.map((k) => btn("pick:" + k.id, html(k.title) + icon("arrow"), "child")).join("")}</section>`
      : "";
  }
  function paper(t) {
    if (s.tab === "events")
      return t.events.length
        ? t.events.map(entry).join("")
        : `<div class="blank">这项任务还没有事件记录</div><div class="info">${childrenHtml(t)}</div>`;
    if (s.tab === "sessions")
      return t.sessions.length
        ? t.sessions
            .map(
              (a, i) => `<section class="session">
    <div class="row"><b>${html(a.agent)}</b><span class="meta">${html(a.by)}　·　${full(a.time)}</span>${ib("session:" + i, "copy", "复制会话编号", "push")}</div><code>${html(a.id)}</code>
  </section>`,
            )
            .join("")
        : '<div class="blank">暂无关联会话</div>';
    return `<div class="info">
    <section><h3>任务编号</h3><div class="row"><code>${html(t.id)}</code>${ib("task-id", "copy", "复制任务编号")}</div></section>
    ${t.delivery_periods?.length ? `<section><h3>交付期次</h3><p>${html(t.delivery_periods.join(" · "))}</p></section>` : ""}
    ${t.knowledge_nodes?.length ? `<section><h3>知识领域</h3><p>${html(t.knowledge_nodes.map(n => n.title).join(" · "))}</p></section>` : ""}
    ${t.goal ? `<section><h3>任务目标</h3><p>${html(t.goal)}</p></section>` : ""}
    ${t.acceptance ? `<section><h3>验收条件</h3><p>${html(t.acceptance)}</p></section>` : ""}
    ${t.parent ? `<section><h3>上级任务</h3>${btn("pick:" + t.parent, html(s.map.get(t.parent).title) + icon("arrow"), "link")}</section>` : ""}
    ${childrenHtml(t)}
    <section id="reader-notes"></section>
    <section><h3>拉取任务</h3><div class="row"><code>${html(command())}</code>${ib("copy", "copy", "复制提示词")}</div></section></div>`;
  }
  const command = () => taskCommand(state.project, s.task);
  function drawReader() {
    unbindFlow();
    const t = current();
    if (!t) {
      $("reader").innerHTML = index.noops.size
        ? `<div class="blank"><p>本项目暂无任务</p>${btn("view:messages", "查看原文与略过理由" + icon("arrow"), "text-btn")}</div>`
        : '<p class="blank">暂无任务，可在「消息」中查看已入账的原文。</p>';
      return;
    }
    const ancestors = [...taskPath(s, t.id)].slice(1).reverse();
    const crumbs = ancestors.map((id) =>
      btn("pick:" + id, html(s.map.get(id).title), "link", `title="${html(s.map.get(id).title)}"`)
    );
    if (crumbs.length > 3) crumbs.splice(1, crumbs.length - 2, btn("ancestors", "…", "link", 'aria-label="所有上级任务"'));
    const path = crumbs.join('<span class="slash">/</span>') || "顶层任务";
    $("reader").innerHTML = `<div class="reader-heading">
    <div class="trail">${ib("close", "back", "返回任务列表", "mobile back")}
      ${s.from === "messages" ? btn("view:messages", icon("back") + "返回消息", "text-btn to-feed") : ""}
      <nav class="breadcrumbs" aria-label="上级任务">${path}</nav>
      <div class="row push desktop">${ib("wide", s.wide ? "shrink" : "expand", s.wide ? "恢复目录" : "展开阅读")}${ib("close", "close", "收起详情")}</div></div>
    <h2>${html(t.title)}</h2><div class="tabs" aria-label="任务详情">
      ${tab("tab:events", "事件记录", t.events.length, s.tab === "events")}
      ${tab("tab:info", "任务信息", null, s.tab === "info")}
      ${tab("tab:sessions", "关联会话", t.sessions.length || null, s.tab === "sessions")}
      ${btn("copy", icon("copy") + '<span class="copylabel">复制提示词</span>', "flat copy-task", 'title="复制提示词" aria-label="复制提示词"')}
    </div></div><div class="scroller" id="paper">${paper(t)}</div>`;
    if ($("reader-notes")) notes($("reader-notes"), "task", t.id);
    if (s.tab === "events" && t.events.length) bindFlow($("paper"), t.events);
    else $("paper").scrollTop = s.scroll.get(paperKey())?.top || 0;
  }
  function toggleSource(key, b) {
    const open = !s.open.has(key);
    if (open) s.open.add(key);
    else s.open.delete(key);
    const el = $("src-" + key);
    el.hidden = !open;
    b.setAttribute("aria-expanded", open);
    b.innerHTML = (open ? "收起原文" : "查看原文") + icon(open ? "up" : "down");
    if (open && el.getBoundingClientRect().bottom > $("paper").getBoundingClientRect().bottom)
      el.scrollIntoView({ block: "nearest" });
  }
  function hideMenu(back = false) {
    if (menuTrigger) menuTrigger.setAttribute("aria-expanded", "false");
    $("pop").hidden = true;
    if (back) menuTrigger?.focus({ preventScroll: true });
    menuTrigger = null;
  }
  function menu(b, body, keyboard) {
    if (menuTrigger === b) {
      hideMenu(true);
      return;
    }
    hideMenu();
    menuTrigger = b;
    b.setAttribute("aria-expanded", true);
    const pop = $("pop");
    pop.innerHTML = body;
    pop.hidden = false;
    const r = b.getBoundingClientRect();
    pop.style.left =
      Math.max(
        10,
        Math.min(
          innerWidth - pop.offsetWidth - 10,
          b.classList.contains("project") ? r.left : r.right - pop.offsetWidth,
        ),
      ) + "px";
    pop.style.top =
      Math.max(
        7,
        r.bottom + pop.offsetHeight + 15 > innerHeight ? r.top - pop.offsetHeight - 5 : r.bottom + 5,
      ) + "px";
    if (keyboard) pop.querySelector("button").focus();
  }
  function sheet(title, body) {
    hideMenu();
    const d = $("sheet");
    if (!d.open) modalTrigger = lastMenuFocus || document.activeElement;
    d.innerHTML = `<div class="sheet-header"><h2 id="sheetName">${title}</h2>${ib("dismiss", "close", "关闭", "push")}</div>${body}`;
    if (!d.open) d.showModal();
    const field = d.querySelector("input,textarea,select");
    field?.focus();
  }
  function dismiss() {
    if ($("sheet").open) $("sheet").close();
    searchFilter = "";
    activeHit = -1;
    modalTrigger?.focus({ preventScroll: true });
    modalTrigger = null;
  }
  async function copy(value, success) {
    const epoch = state.projectEpoch;
    try {
      await navigator.clipboard.writeText(value);
      if (epoch === state.projectEpoch) toast(success);
    } catch {
      if (epoch !== state.projectEpoch || daily.hidden) return;
      sheet(
        "手动复制",
        `<div class="sheet-body"><label class="field">选中文字后按 Ctrl+C 复制<input id="clip" readonly value="${html(value)}"></label></div>`,
      );
      $("clip").select();
    }
  }
  const highlight = (text, q) => {
    const i = text.toLowerCase().indexOf(q);
    if (!q || i < 0) return html(text);
    return (
      html(text.slice(0, i)) +
      "<mark>" +
      html(text.slice(i, i + q.length)) +
      "</mark>" +
      html(text.slice(i + q.length))
    );
  };
  function find(filter) {
    searchFilter = filter;
    sheet(
      filter === "original" ? "消息原文" : "搜索",
      `<div class="search-line">${icon("find")}<input type="search" id="query" aria-label="搜索内容" placeholder="搜索任务、原文或发言人…" autocomplete="off"></div>
    <div id="filters" class="tabs"></div><div class="sheet-body scroller" id="hits"></div>`,
    );
    hits();
  }
  function hits(limit = 50) {
    const q = $("query").value.toLowerCase().trim(),
      match = (...values) => values.join(" ").toLowerCase().includes(q);
    const tasks = s.tasks.filter((t) => match(t.title, t.id, ...(t.delivery_periods || []),
      ...(t.knowledge_nodes || []).flatMap((n) => [n.title, n.id, ...(n.aliases || [])])));
    const messages = s.messages.filter((e) => match(e.id, e.platform_id, e.text, e.by, e.room.id));
    $("filters").innerHTML =
      tab("filter:all", "全部", null, searchFilter === "all") +
      tab("filter:tasks", "任务", tasks.length, searchFilter === "tasks") +
      tab("filter:original", "原文", messages.length, searchFilter === "original");
    const tHtml =
      searchFilter === "original"
        ? ""
        : tasks
            .slice(0, limit)
            .map((t) =>
              btn(
                "hit:" + t.id,
                `<span class="row"><strong>${highlight(t.title, q)}</strong><span class="stamp">${html(t.id)}</span></span><span class="snippet">${t.parent ? html(s.map.get(t.parent).title) : "顶层任务"}</span>`,
                "hit",
              ),
            )
            .join("");
    const mHtml =
      searchFilter === "tasks"
        ? ""
        : messages
            .slice(0, limit)
            .map((e) =>
              btn(
                "locate:" + e.id,
                `<span class="row"><strong>${highlight(e.by, q)} · ${html(roomLabel(e.room))}</strong><span class="stamp">${full(e.time)}</span></span><span class="snippet">${highlight(e.text || "（无文本）", q)}</span>`,
                "hit",
              ),
            )
            .join("");
    $("hits").innerHTML =
      (searchFilter === "original" ? "" : tHtml) + (searchFilter === "tasks" ? "" : mHtml) ||
      '<p class="blank">没有匹配的记录</p>';
    if (
      (searchFilter !== "original" && tasks.length > limit) ||
      (searchFilter !== "tasks" && messages.length > limit)
    )
      $("hits").insertAdjacentHTML(
        "beforeend",
        btn("results:" + (limit + 50), "查看更多结果", "flat load"),
      );
    $("hits").scrollTop = 0;
    activeHit = -1;
  }

  let lastMenuFocus = null;
  function act(b, keyboard) {
    lastMenuFocus = $("pop").contains(b) ? menuTrigger : null;
    const [op, ...tail] = b.dataset.act.split(":");
    const id = tail.join(":");
    if (!["project", "tools", "ancestors"].includes(op)) hideMenu();
    switch (op) {
      case "facet":
        chooseFacet(id);
        break;
      case "tools":
        menu(
          b,
          btn("theme", appearance.themeLabel()) +
            btn("review", icon("review") + "复核与调试") +
            btn("notes", icon("note") + "已存备注") +
            btn("sync", "刷新项目") +
            btn("exit", "退出登录"),
          keyboard,
        );
        break;
      case "theme":
        appearance.toggleTheme();
        lastMenuFocus?.focus({ preventScroll: true });
        break;
      case "sync":
      case "exit":
        $(op).click();
        break;
      case "project":
        menu(
          b,
          '<div class="meta">切换项目</div>' +
            [...$("project").options]
              .map((p) =>
                btn(
                  "choose:" + p.value,
                  icon("folder") +
                    html(p.text) +
                    (project.id === p.value ? '<span class="push">' + icon("check") + "</span>" : ""),
                ),
              )
              .join(""),
          keyboard,
        );
        break;
      case "choose":
        if (id !== state.project) {
          $("project").value = id;
          $("project").dispatchEvent(new Event("change"));
        }
        break;
      case "latest":
        toLatest();
        break;
      case "more":
      case "newer":
        remember();
        s.windows.get(positionKey())[op] = true;
        drawMessages();
        break;
      case "results": {
        const y = $("hits").scrollTop;
        hits(Number(id));
        $("hits").scrollTop = y;
        break;
      }
      case "view":
        switchView(id);
        break;
      case "channel":
        changeSource(Number(id));
        break;
      case "topic": {
        const m = s.byId.get(id);
        changeSource(m.room.index, topicOf(m));
        break;
      }
      case "alltopics":
        changeSource(s.channel, 0);
        break;
      case "locate":
        if ($("sheet").open) dismiss();
        locateMessage(id);
        break;
      case "pick":
        openTask(id, null, "events", keyboard);
        break;
      case "hit":
        dismiss();
        openTask(id);
        break;
      case "jump":
        dismiss();
        openTask(eventOf(id).owner, id);
        break;
      case "fold-all":
      case "fold":
      case "reveal-path":
      case "repack":
        changeTree(op, id);
        break;
      case "close":
        goList();
        break;
      case "wide":
        remember();
        s.wide = !s.wide;
        setLayout();
        drawReader();
        $("outline").scrollTop = s.treeY;
        break;
      case "tab":
        remember();
        s.tab = id;
        drawReader();
        break;
      case "source":
        toggleSource(id, b);
        break;
      case "ancestors":
        menu(b, [...taskPath(s, s.task)].slice(1).reverse()
          .map((key) => btn("pick:" + key, html(s.map.get(key).title))).join(""), keyboard);
        break;
      case "task-id":
        copy(s.task, "已复制任务编号");
        break;
      case "copy":
        copy(command(), "已复制任务提示词");
        break;
      case "session":
        copy(current().sessions[Number(id)].id, "已复制会话编号");
        break;

      case "find":
        find("all");
        break;
      case "filter":
        searchFilter = id;
        hits();
        $("query").focus();
        break;

      case "notes":
        openReview();
        $("saved").click();
        break;
      case "review":
        openReview(id);
        break;
      case "dismiss":
        dismiss();
        break;
    }
    lastMenuFocus = null;
    if (
      (keyboard || ["tab", "fold", "fold-all", "wide"].includes(op)) &&
      !b.isConnected &&
      !$("sheet").open &&
      !menuTrigger &&
      !["pick", "close", "hit", "jump", "filter"].includes(op)
    ) {
      document
        .querySelector('[data-act="' + escId(b.dataset.act) + '"]')
        ?.focus({ preventScroll: true });
    }
  }

  daily.addEventListener("click", (e) => {
    const b = e.target.closest("button[data-act]");
    if (b && !b.disabled) act(b, e.detail === 0);
    else if (!$("pop").contains(e.target)) hideMenu();
    if (e.target === $("sheet")) {
      const r = $("sheet").getBoundingClientRect();
      if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom)
        dismiss();
    }
  });
  daily.addEventListener("change", (e) => {
    if (e.target.id === "facet-choice") chooseFacet(s.facet, e.target.value);
    if (e.target.id === "roomPicker") changeSource(Number(e.target.value));
    if (e.target.id === "topicPicker") changeSource(s.channel, Number(e.target.value));
  });
  daily.addEventListener("input", (e) => {
    if (e.target.id === "query") hits();
  });
  $("sheet").addEventListener("cancel", (e) => {
    e.preventDefault();
    dismiss();
  });
  document.addEventListener("keydown", (ev) => {
    if (daily.hidden || !s || ev.isComposing || document.querySelector("dialog[open]:not(#sheet)"))
      return;
    const key = ev.key;
    if ($("sheet").open) {
      if (key === "Escape" && !ev.isComposing) {
        ev.preventDefault();
        dismiss();
        return;
      }
      if (ev.target.id === "query" && ["ArrowDown", "ArrowUp", "Enter"].includes(key)) {
        const rows = Array.from($("hits").querySelectorAll(".hit"));
        if (!rows.length) return;
        ev.preventDefault();
        if (key === "Enter") {
          rows[Math.max(activeHit, 0)].click();
          return;
        }
        rows[activeHit]?.classList.remove("active");
        activeHit =
          key === "ArrowDown"
            ? (activeHit + 1) % rows.length
            : activeHit < 1
              ? rows.length - 1
              : activeHit - 1;
        rows[activeHit].classList.add("active");
        rows[activeHit].scrollIntoView({ block: "nearest" });
      }
      return;
    }
    if (s.view === "wiki" && !menuTrigger) return;
    if ((ev.ctrlKey || ev.metaKey) && key.toLowerCase() === "k") {
      ev.preventDefault();
      find("all");
      return;
    }
    if (menuTrigger) {
      if (key === "Escape") {
        hideMenu(true);
        return;
      }
      if (key === "ArrowDown" || key === "ArrowUp") {
        ev.preventDefault();
        const rows = Array.from($("pop").querySelectorAll("button")),
          i = rows.indexOf(document.activeElement);
        rows[(i + (key === "ArrowDown" ? 1 : rows.length - 1)) % rows.length].focus();
        return;
      }
      if (key === "Tab") hideMenu();
      return;
    }
    if (key === "Escape") {
      if (s.view === "tasks" && s.treePreview && !s.wide) {
        changeTree("repack");
        return;
      }
      if (s.view === "messages") {
        if (s.topics.get(s.channel)) changeSource(s.channel, 0);
        else switchView("tasks");
      } else if (s.wide) {
        remember();
        s.wide = false;
        draw();
      } else if (!s.overview) goList();
      return;
    }
    if (
      ev.altKey ||
      ev.ctrlKey ||
      ev.metaKey ||
      ev.shiftKey ||
      s.view !== "tasks" ||
      mobile.matches ||
      s.wide
    )
      return;
    if (key === "ArrowUp" || key === "ArrowDown") {
      if (ev.target !== document.body && !$("outline").contains(ev.target)) return;
      const rows = Array.from($("outline").querySelectorAll('[data-act^="pick:"]'));
      const action = ev.target.dataset.act || "";
      const selected = action.startsWith("pick:") || action.startsWith("fold:") ? action.slice(5) : s.task;
      const visible = [...taskPath(s, selected)].find((id) => $("node-" + id));
      const index = rows.findIndex((row) => row.dataset.act === "pick:" + visible);
      const next = rows[index + (key === "ArrowDown" ? 1 : -1)];
      if (next) {
        ev.preventDefault();
        openTask(next.dataset.act.slice(5), null, "events", true, true);
      }
    }
  });
  window.addEventListener("resize", () => hideMenu());
  document.addEventListener(
    "scroll",
    (e) => {
      if (menuTrigger && !$("pop").contains(e.target)) hideMenu();
    },
    true,
  );
  $("back-reader").onclick = show;
  function leaveWiki() {
    const frame = $("project-wiki").firstChild?.projectWiki;
    if (frame?.canLeave?.() !== false) return true;
    if (frame.currentUrl && frame.currentUrl !== location.href)
      history.pushState(null, "", frame.currentUrl);
    return false;
  }
  function dropWiki() {
    $("project-wiki").replaceChildren();
    $("project-wiki").hidden = true;
    if (location.hash.startsWith("#wiki/")) history.replaceState(null, "", location.pathname + location.search);
  }
  function relatedTasks(library, node) {
    const tasks = new Map();
    for (const [event, { run, action }] of index.knowledge) {
      if (run.wiki.library !== library || index.replacements.has(event) ||
          ![...(action.knowledge_ids || []), ...(action.wiki_refs || [])].includes(node)) continue;
      const task = s.map.get(action.task_id);
      if (!task) continue;
      if (!tasks.has(task.id)) tasks.set(task.id, { id: task.id, title: task.title, versions: [] });
      const versions = tasks.get(task.id).versions;
      if (!versions.includes(run.wiki.version)) versions.push(run.wiki.version);
    }
    return [...tasks.values()];
  }
  function mountWiki(target = {}) {
    const library = state.libraries.get(project.id);
    const epoch = state.projectEpoch;
    const frame = document.createElement("iframe");
    const active = () => frame.isConnected && state.projectEpoch === epoch && state.token;
    const address = (version, id, section) => {
      const parts = [project.id, library, version, id || ""];
      if (section) parts.push(section);
      return location.origin + location.pathname + "#wiki/" + parts.map(encodeURIComponent).join("/");
    };
    // The child has no login, bearer value or arbitrary network endpoint.
    frame.projectWiki = {
      library, target, address, project: project.id,
      async request(operation, payload) {
        if (!active() || !/^[a-z]+$/.test(operation)) throw new DOMException("", "AbortError");
        const result = await api(url("/wiki/" + operation), "POST", { ...payload, library });
        if (!active()) throw new DOMException("", "AbortError");
        return result;
      },
      sync(version, id, section, replace) {
        const next = address(version, id, section);
        this.currentUrl = next;
        if (!active() || next === location.href) return;
        history[replace ? "replaceState" : "pushState"](null, "", next);
      },
      related: (node) => active() ? relatedTasks(library, node) : [],
      task: (id) => { if (active() && leaveWiki()) openTask(id); },
    };
    frame.title = "项目知识库";
    frame.src = "/ui/wiki/index.html";
    $("project-wiki").replaceChildren(frame);
  }
  function route(target) {
    if (!s) return;
    if (!target) {
      if (s.view === "wiki") switchView("tasks");
      return;
    }
    if (target.invalid || target.project !== project.id || target.library !== state.libraries.get(project.id)) {
      toast("此知识库链接不可用，请核对项目和阅读权限");
      return;
    }
    if (!leaveWiki()) return;
    remember();
    unbindFlow();
    hideMenu();
    s.view = "wiki";
    mountWiki(target);
    show();
  }
  return { update, clear, show, toast, route, leaveWiki };
})();
