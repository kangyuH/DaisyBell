const styles = document.createElement("link");
styles.rel = "stylesheet";
styles.href = "/ui/sessions.css";
document.head.append(styles);

// Task conversations have their own lifecycle. Leaving a view only drops its subscription.
export const taskSessions = (() => {
  const esc = (s) =>
    String(s ?? "").replace(
      /[&<>"']/g,
      (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c],
    );
  const icons = {
    folder: "M3 6h7l2 2h9v12H3zM3 10h18",
    close: "M5 5l14 14M19 5 5 19",
    terminal: "M4 5l7 7-7 7M13 19h7",
    down: "M6 9l6 6 6-6",
    add: "M12 4v16M4 12h16",
    expand: "M3 9V3h6m6 0h6v6m0 6v6h-6m-6 0H3v-6",
    send: "M12 21V4m-7 7 7-7 7 7",
    stop: "M6 6h12v12H6z",
    file: "M16 7 7 16a2 2 0 0 0 3 3L20 9a4 4 0 0 0-6-6L4 13a6 6 0 0 0 9 8l8-8",
    device: "M2 4h20v13H2zM8 21h8m-4-4v4",
    copy: "M8 8h12v13H8zM4 16V4h12",
  };
  const svg = (key) => `<svg aria-hidden="true" viewBox="0 0 24 24"><path d="${icons[key]}"/></svg>`;
  const button = (op, label, cls = "", attrs = "") =>
    `<button type="button" class="${cls}" data-sc="${op}" ${attrs}>${label}</button>`;
  const icon = (op, key, label, cls = "") =>
    button(op, svg(key), cls + " sc-icon", `title="${label}" aria-label="${label}"`);
  const option = (id, label, current) =>
    `<option value="${esc(id)}" ${id === current ? "selected" : ""}>${esc(label)}</option>`;
  const status = {
    online: "在线",
    unavailable: "连接或沙箱不可用",
    registered: "已登记 · 未接通",
    unknown: "未检测",
  };
  const effort = { minimal: "极低", low: "低", medium: "中", high: "高", xhigh: "极高", max: "最高" };
  const short = (s) => s.split("_").pop().slice(0, 8);
  const when = (s) =>
    new Date(s * 1000).toLocaleString("zh-CN", {
      month: "numeric",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    });
  const dialog = (cls, label) => {
    const node = document.createElement("dialog");
    node.className = "sc " + cls;
    node.setAttribute("aria-label", label);
    document.body.append(node);
    return node;
  };
  const chat = dialog("sc-chat", "任务会话");
  const panel = dialog("sc-panel", "会话设置");
  const inside = (root, key) => root.querySelector("[data-field='" + key + "']");
  const field = (key, name, options) => `<select data-field="${key}" aria-label="${name}">${options}</select>`;
  const id = () => crypto.randomUUID();
  const notice = '<div class="sc-note" role="status"></div>';
  let active = null;

  function reset() {
    active?.stop();
    active = null;
    panel.close();
    chat.close();
    panel.replaceChildren();
    chat.replaceChildren();
  }

  function mount(host, { task, title, base, api, token, count }) {
    if (active && active.task === task && active.base === base && active.token === token) {
      // A background snapshot can rebuild the reader during editing or a turn.
      host.replaceWith(active.host);
      active.update(title, count);
      return;
    }
    reset();
    host.classList.add("sc");
    const life = new AbortController();
    let current,
      data,
      selected,
      stream,
      draftFiles = [],
      saving = false,
      pending,
      chatEpoch = 0,
      generation = 0;
    const live = () => active === ctx && host.isConnected;
    const ctx = (active = {
      task,
      base,
      token,
      host,
      update(nextTitle, nextCount) {
        title = nextTitle;
        count = nextCount;
        if (data) count(data.sessions.length);
      },
      stop() {
        life.abort();
        stream?.abort();
      },
    });
    const call = async (op, values = {}) => {
      const result = await api(base + op, "POST", { task_id: task, ...values });
      if (!live()) throw new DOMException("Discarded view", "AbortError");
      return result;
    };
    const device = (name) => data?.devices.find((d) => d.id === name);
    const session = () => data.sessions.find((s) => s.id === current);
    const selectedDevice = () => device(selected);
    const busy = (d) => data.sessions.find((s) => s.device === d.id && s.running);
    const pick = (key) => inside(panel, key).value;
    const showError = (e) => {
      if (!live() || e.name === "AbortError") return;
      const target = panel.open ? panel : chat.open ? chat : host;
      const line = target.querySelector(".sc-note");
      if (line) line.textContent = e.message || "请求失败，请重试。";
    };
    const show = (name, body, actions = "") => {
      panel.innerHTML = `<div class="sc-row"><h2>${name}</h2>${icon("dismiss", "close", "关闭设置", "sc-push")}</div>
          ${body}${notice}<div class="sc-row sc-end">${actions}</div>`;
      if (!panel.open) panel.showModal();
    };
    const toggle = (d) =>
      button(
        "access",
        (d.readonly ? "外部只读" : "外部可写") + `<i class="sc-switch"></i>`,
        "sc-toggle",
        `role="switch" aria-checked="${d.readonly}" aria-label="外部只读" ${!d.exists || !d.valid || (d.readonly && (d.source_only || !data.can_write)) ? "disabled" : ""}`,
      );
    function draw() {
      const d = selectedDevice();
      host.innerHTML = `<div class="sc-row sc-bar">
          ${button("files", svg("folder") + "任务工作空间", "", d.exists ? "" : "disabled")}
          ${button("spaces", esc(d.label) + svg("down"), "sc-muted")}
          <span class="sc-push"></span>${toggle(d)}
          ${button("new", svg("add") + "新建会话", "sc-primary")}
        </div>
        <div class="sc-row sc-caption">
          <span>${d.exists ? "同设备、同任务共享" : "首次创建会话时建立工作区"}</span>
          <span>${d.valid ? status[d.status] : "挂载已变更"}${d.source_only ? " · 仅挂载选定源码" : ""}</span>
          ${button("devices", svg("device") + "设备管理", "sc-push")}
        </div>${notice}
        ${
          data.sessions
            .map(
              (s, i) => `<div class="sc-row sc-entry">
          ${button(
            "open:" + i,
            svg("terminal") +
              `<span><strong>${esc(s.title || "新会话")}</strong>
          <small>Codex　·　${esc(device(s.device)?.label || s.device)}　·　${when(s.created)}${s.running ? "　·　执行中" : ""}</small></span>`,
            "sc-grow",
          )}
          ${button("open:" + i, "进入 ↗", "sc-muted")}
        </div>`,
            )
            .join("") || '<p class="sc-empty">还没有从工作台创建的会话</p>'
        }
        ${data.handoffs.length ? button("summaries", "已确认的任务交接 · " + data.handoffs.length, "sc-muted") : ""}`;
      count(data.sessions.length);
    }
    async function reload(probe = false) {
      const request = ++generation;
      const next = await call("catalog", { probe });
      if (request !== generation) return;
      if (!probe && data) for (const d of next.devices) d.status = device(d.id)?.status || d.status;
      data = next;
      if (!selectedDevice()) selected = data.default_device;
      draw();
    }
    function devices(edit = false) {
      show(
        edit ? "设备管理" : "切换工作区",
        `<p>${edit ? "工作区根目录按设备设置，修改只影响新工作区。" : "同一任务在各设备独立保存文件和外部权限。下方会话列表仍显示所有设备。"}</p>` +
          data.devices
            .map(
              (d, i) => `<div class="sc-block">
          <div class="sc-row">${svg("device")}<strong>${esc(d.label)}</strong><small>${status[d.status]}</small>
          ${
            edit
              ? ""
              : d.exists
                ? button("choose:" + i, selected === d.id ? "✓ 当前" : "切换", "sc-push")
                : button("here:" + i, "新建会话", "sc-push", d.status === "online" ? "" : "disabled")
          }</div>
          <p>Codex · ${d.exists ? (d.readonly ? "外部只读" : "外部可写") : "还没有工作区"}${d.id === data.default_device ? " · 项目默认" : ""}</p>
          ${
            edit
              ? `<p>${d.source_only ? "项目目录 · 只读源码视图" : "项目目录"}</p><code>${esc(d.directory)}</code><p>工作区根目录</p>
            ${
              d.roots.length
                ? `<div class="sc-row">${field("root" + i, "工作区根目录", d.roots.map((r) => option(r, r, d.root)).join(""))}
             ${button("root:" + i, "保存")}</div>`
                : `<code>${esc(d.root)}</code>`
            }
            ${data.admin && d.id !== data.default_device ? button("preferred:" + i, "设为项目默认设备和 Agent") : ""}`
              : `<code>${esc(d.workspace)}</code>`
          }</div>`,
            )
            .join(""),
        button("probe", "重新检测", "sc-muted") +
          button(edit ? "spaces" : "devices", edit ? "切换工作区" : "设备管理") +
          button("dismiss", "完成", "sc-primary sc-push"),
      );
    }
    const modelChoices = (d, model) =>
      Object.keys(d.models)
        .map((m) => option(m, m, model))
        .join("");
    const efforts = (d, model, setting) => d.models[model].map((e) => option(e, effort[e], setting)).join("");
    function launch(preferred = data.default_device) {
      show(
        "新建会话",
        `<p>${esc(title)}</p><div class="sc-grid">
        <label>执行设备${field("device", "执行设备", data.devices.map((d) => option(d.id, d.label + " · " + status[d.status], preferred)).join(""))}</label>
        <label>Agent${field("agent", "Agent", option("codex", "Codex", data.default_agent))}</label>
        <label>模型${field("model", "模型", "")}</label>
        <label>推理强度${field("effort", "推理强度", "")}</label>
        </div><div class="sc-block" id="sc-preview"></div>
        ${data.admin ? '<label class="sc-row"><input type="checkbox" data-field="preferred">将设备和 Agent 设为项目默认值</label>' : ""}`,
        button("devices", "设备管理", "sc-muted") +
          button("dismiss", "取消", "sc-push") +
          button("create", "创建会话", "sc-primary"),
      );
      panel.dataset.key = id();
      preview();
    }
    function preview() {
      const d = device(pick("device"));
      inside(panel, "model").innerHTML = modelChoices(d);
      inside(panel, "effort").innerHTML = efforts(d, pick("model"), "high");
      panel.querySelector("#sc-preview").innerHTML = `<div class="sc-row">${svg("folder")}<b>/workspace</b>
        <small class="sc-push">${d.readonly ? "外部只读" : "外部可写"}</small></div>
        <code>${esc(d.workspace)}</code><p>${
          !d.valid
            ? "挂载已变更，请核查配置。"
            : d.status !== "online"
              ? "设备尚不可用，请在设备管理中重新检测。"
              : d.exists
                ? "复用本机工作区，单独保存对话。"
                : "在该设备首次建立，不复制其他设备的文件。"
        }</p>`;
      panel.querySelector('[data-sc="create"]').disabled = !d.valid || d.status !== "online";
    }
    let approval;
    function access() {
      const d = selectedDevice(),
        running = busy(d);
      if (!d.exists) return;
      approval = { device: d.id, revision: d.revision, readonly: !d.readonly, turn: running?.running };
      show(
        d.readonly ? "允许写入全部外部挂载？" : "恢复外部只读？",
        `<p>${esc(d.label)} · ${esc(task)} 的全部会话将共用此设置。工作区内部始终可写。</p>
        ${d.mounts.map((m) => `<code>${esc(m)}</code>`).join("")}
        <p>${running ? "必须先中断当前执行。已经写入的内容不会撤销。" : "从下一条指令起生效。"}</p>
        <p>此开关只控制挂载写权限。网络、模型和工具权限不会改变。</p>`,
        button("dismiss", "取消", "sc-push") +
          button(
            "confirm-access",
            (running ? "中断并" : "") + (d.readonly ? "允许写入" : "恢复只读"),
            "sc-primary",
          ),
      );
    }
    async function workFiles() {
      const d = selectedDevice();
      const result = await call("files", { device: d.id });
      show(
        "任务工作空间",
        `<p>${esc(d.label)} · ${esc(task)} · ${d.readonly ? "外部只读" : "外部可写"}</p>
        <code>${esc(d.workspace)}</code><p>/project → ${esc(d.directory)}</p>
        <div class="sc-block"><b>/workspace · 顶层文件</b>
        ${
          result.files
            .map(
              (file, i) => `<div class="sc-row"><code>${esc(file)}</code>
        ${chat.open ? button("mention:" + i, "引用", "sc-push") : ""}</div>`,
            )
            .join("") || "<p>暂无文件</p>"
        }</div>`,
        button("dismiss", "完成", "sc-primary sc-push"),
      );
      panel.files = result.files;
    }

    async function watch(turn, signal, receive) {
      const response = await fetch(base + "watch", {
        method: "POST",
        signal,
        cache: "no-store",
        redirect: "error",
        headers: { Authorization: "Bearer " + token, "Content-Type": "application/json" },
        body: JSON.stringify({ task_id: task, turn_id: turn }),
      });
      if (!response.ok) throw new Error("无法读取本轮执行，请重新连接。");
      const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
      let buf = "",
        answer = "";
      while (true) {
        const chunk = await reader.read();
        if (chunk.done) throw new Error("连接已断开，执行可能仍在继续。");
        buf += chunk.value;
        const lines = buf.split("\n");
        buf = lines.pop();
        for (const line of lines) {
          const event = JSON.parse(line);
          answer = event.answer ?? answer + (event.delta || "");
          receive?.(answer, event.usage);
          if (event.status !== "running") return;
        }
      }
    }
    const resultLabel = {
      failed: "本轮未完成，请检查执行端。",
      unavailable: "工作区或沙箱不可用，本轮未执行。",
      interrupted: "已中断",
      lost: "执行结果未知，请核对文件后再决定是否重试。",
      resume_failed: "原生线程无法恢复。可手动新建会话，保留工作区与已确认的任务交接。",
    };
    function usage(value) {
      const meter = inside(chat, "usage");
      meter.textContent = "上下文 —";
      if (!value) return;
      const { used, window: limit } = value;
      const rate = limit ? Math.round((1000 * used) / limit) / 10 : null;
      const text = rate === null ? used.toLocaleString() + " tokens" : rate + "%";
      meter.innerHTML =
        (limit ? `<meter min="0" max="${limit}" value="${used}"></meter>` : "") + " 上下文 " + esc(text);
      meter.title = used.toLocaleString() + (limit ? " / " + limit.toLocaleString() : "") + " tokens";
    }
    function turnHtml(t) {
      const foot = resultLabel[t.status] || "";
      return `<article class="sc-turn">
        <div class="sc-user">${esc(t.prompt)}${t.files.map((f) => `<small>${esc(f.name)} · ${f.size} B</small>`).join("")}</div>
        <div class="sc-row">${svg("terminal")}<b>Codex</b><small>${esc(t.model)} · ${esc(effort[t.effort])} · ${t.readonly ? "外部只读" : "外部可写"}</small></div>
        <div class="sc-answer">${esc(t.answer)}</div>
        ${t.status === "running" ? '<small class="sc-live">正在执行…</small>' : ""}
        ${foot ? `<small>${foot}</small>` : ""}
        ${t.status === "resume_failed" ? button("new-here", "带任务新开") : ""}
        ${
          t.status === "completed" && !data.handoffs.some((h) => h.turn_id === t.id)
            ? button("handoff:" + t.id, "写入任务交接", "sc-muted")
            : ""
        }
        </article>`;
    }
    function chatHeader() {
      const d = selectedDevice(),
        s = session();
      chat.querySelector(".sc-heading").innerHTML = `<div class="sc-grow">
          <h2>${esc(s.title || title)}</h2><small>Codex　·　${esc(d.label)}　·　${short(s.id)}</small></div>
        ${toggle(d)}${icon("files", "folder", "工作区文件")}${icon("wide", "expand", "切换全屏")}
        ${icon("close", "close", "关闭会话窗口")}`;
    }
    function composer() {
      const d = selectedDevice(),
        s = session(),
        running = busy(d);
      const disabled =
        !d.valid || (!d.readonly && !data.can_write) || d.status !== "online" || !!running || saving;
      inside(chat, "prompt").disabled = !d.valid || saving;
      inside(chat, "actions").innerHTML = s.running
        ? icon("interrupt", "stop", "中断执行", "sc-primary")
        : button(
            "send",
            svg("send"),
            "sc-icon sc-primary",
            'title="发送" aria-label="发送" ' + (disabled ? "disabled" : ""),
          );
      inside(chat, "hint").textContent = running
        ? s.running
          ? "关闭窗口不影响本轮执行"
          : "此工作区有其他会话正在执行"
        : !d.valid
          ? "挂载已变更"
          : d.status !== "online"
            ? "执行设备不可用"
            : !d.readonly && !data.can_write
              ? "外部可写，需要写入权限"
              : "Enter 发送 · Shift + Enter 换行";
      for (const node of chat.querySelectorAll("select, [data-sc='attach']")) node.disabled = disabled;
    }
    async function history(older = false) {
      const sid = current,
        epoch = older ? chatEpoch : ++chatEpoch;
      const feed = inside(chat, "feed");
      const reply = await call("history", { session_id: sid, before: older ? feed.dataset.before : undefined });
      if (!chat.open || current !== sid || epoch !== chatEpoch) return;
      const turns = reply.turns,
        last = turns.at(-1);
      const content =
        (reply.more ? button("older", "查看更早的对话", "sc-muted") : "") + turns.map(turnHtml).join("");
      feed.dataset.before = turns[0]?.id || "";
      if (older) {
        const height = feed.scrollHeight;
        feed.querySelector('[data-sc="older"]')?.remove();
        feed.insertAdjacentHTML("afterbegin", content);
        feed.scrollTop += feed.scrollHeight - height;
        return;
      }
      const intro = `<div class="sc-start">${svg("terminal")}<h2>${esc(title)}</h2>
        <p>已关联任务 ${esc(task)} · ${esc(selectedDevice().label)}</p>
        <p>/workspace 内可读写。${selectedDevice().source_only ? "/project 只提供选定的项目源码，不能写入。" : "/project 与外部挂载遵循上方开关。"}</p>
        ${data.handoffs.length ? button("summaries", "查看任务交接 · " + data.handoffs.length) : ""}</div>`;
      feed.innerHTML = content || intro;
      feed.scrollTop = feed.scrollHeight;
      usage(turns.findLast((t) => t.usage)?.usage);
      session().running = last?.status === "running" ? last.id : null;
      composer();
      chatHeader();
      stream?.abort();
      const owner = busy(selectedDevice());
      if (!owner) return;
      const sub = (stream = new AbortController());
      const target = feed.querySelector(".sc-turn:last-child .sc-answer");
      watch(owner.running, sub.signal, (text, value) => {
        if (!live() || sub.signal.aborted || owner.id !== sid) return;
        const follow = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 100;
        target.textContent = text;
        if (value) usage(value);
        if (follow) feed.scrollTop = feed.scrollHeight;
      })
        .then(async () => {
          if (sub.signal.aborted || !live()) return;
          await reload();
          if (chat.open && current === sid && !sub.signal.aborted) await history();
        })
        .catch((e) => {
          if (!live() || sub.signal.aborted) return;
          showError(e);
          inside(chat, "actions").innerHTML = button("reconnect", "重新连接");
        });
    }
    async function open(s) {
      if (!device(s.device)) throw new Error("此会话的设备未登记。");
      if (chat.open) {
        stream?.abort();
        chatEpoch++;
      }
      current = s.id;
      selected = s.device;
      const d = selectedDevice();
      draftFiles = [];
      pending = null;
      saving = false;
      draw();
      chat.innerHTML = `<div class="sc-row sc-heading"></div>
        <div data-field="feed" class="sc-feed"><p>正在读取对话…</p></div>
        <div class="sc-compose">${notice}
        <div class="sc-input">
          <div class="sc-row sc-files" data-field="files"></div>
          <textarea aria-label="输入指令" data-field="prompt" rows="3" maxlength="32000" placeholder="输入指令，或按 @ 引用工作区文件"></textarea>
          <div class="sc-row sc-controls">${icon("attach", "file", "添加附件")}
          <input type="file" multiple hidden data-field="upload"/>
          ${field("model", "模型", modelChoices(d, s.model))}
          ${field("effort", "推理强度", efforts(d, d.models[s.model] ? s.model : Object.keys(d.models)[0], s.effort))}
          <small class="sc-push" data-field="usage">上下文 —</small><div data-field="actions"></div></div>
        </div>
        <div class="sc-row sc-foot">${button("files", svg("folder") + "/workspace")}${button("summaries", "任务依据")}
        <small class="sc-push" data-field="hint"></small></div></div>`;
      chatHeader();
      if (!chat.open) chat.showModal();
      inside(chat, "prompt").focus();
      await history();
    }

    function attached() {
      inside(chat, "files").innerHTML = draftFiles
        .map((f, i) => button("detach:" + i, esc(f.name) + " · " + Math.ceil(f.size / 1024) + " KB　×", "sc-tag"))
        .join("");
    }
    async function encode(file) {
      const bytes = new Uint8Array(await file.arrayBuffer());
      let raw = "";
      for (let i = 0; i < bytes.length; i += 8192) raw += String.fromCharCode(...bytes.subarray(i, i + 8192));
      return { name: file.name, data: btoa(raw) };
    }
    async function send() {
      if (saving || !chat.open) return;
      const prompt = inside(chat, "prompt");
      const d = selectedDevice(),
        sid = current;
      if (saving || busy(d)) return;
      if (!prompt.value.trim()) return prompt.focus();
      const args = {
        session_id: sid,
        revision: d.revision,
        agent: "codex",
        model: inside(chat, "model").value,
        effort: inside(chat, "effort").value,
        prompt: prompt.value,
      };
      saving = true;
      composer();
      try {
        args.files = await Promise.all(draftFiles.map(encode));
        if (!live() || !chat.open || current !== sid) return;
        const signature = JSON.stringify(args);
        if (!pending || pending.signature !== signature) pending = { key: id(), signature };
        await call("send", { ...args, request_key: pending.key });
        if (!chat.open || current !== sid) return;
        pending = null;
        prompt.value = "";
        draftFiles = [];
        attached();
        chat.querySelector(".sc-note").textContent = "";
        await reload();
        if (chat.open && current === sid) await history();
      } catch (e) {
        if (e.status === 409 && live() && current === sid) {
          await reload();
          if (chat.open) await history();
        }
        throw e;
      } finally {
        if (live() && chat.open && current === sid) {
          saving = false;
          composer();
          prompt.focus();
        }
      }
    }

    async function act(b) {
      const [op, key] = b.dataset.sc.split(":");
      const d = selectedDevice();
      const target = data?.devices[Number(key)];
      const prompt = inside(chat, "prompt");
      switch (op) {
        case "probe":
          await reload(true);
          devices(true);
          return;
        case "devices":
          return devices(true);
        case "spaces":
          return devices();
        case "new":
          return launch();
        case "new-here":
          return launch(selected);
        case "here":
          return launch(target.id);
        case "create": {
          const { session_id: sid } = await call("create", {
            device: pick("device"),
            agent: pick("agent"),
            model: pick("model"),
            effort: pick("effort"),
            set_default: !!inside(panel, "preferred")?.checked,
            request_key: panel.dataset.key,
          });
          await reload();
          panel.close();
          return open(data.sessions.find((s) => s.id === sid));
        }
        case "open":
          return open(data.sessions[Number(key)]);
        case "choose":
          selected = target.id;
          draw();
          panel.close();
          return;
        case "preferred":
          await call("defaults", { device: target.id, agent: "codex" });
          await reload();
          return devices(true);
        case "root":
          await call("root", { device: target.id, root: pick("root" + key) });
          await reload();
          return devices(true);
        case "files":
          return workFiles();
        case "access":
          if (!saving) access();
          return;
        case "confirm-access": {
          const { device: deviceId, revision, readonly, turn } = approval;
          if (deviceId !== d.id || revision !== d.revision || (busy(d) && busy(d).running !== turn)) {
            panel.close();
            await reload();
            throw new Error("工作区状态已变化，请重新确认。");
          }
          if (turn) {
            await call("interrupt", { turn_id: turn });
            await watch(turn, life.signal);
          }
          try {
            await call("access", { device: deviceId, revision, readonly, confirmed: true });
          } catch (error) {
            if (error.status === 409) {
              panel.close();
              await reload();
              if (chat.open) await history();
            }
            throw error;
          }
          panel.close();
          await reload();
          if (chat.open) {
            chatHeader();
            composer();
          }
          return;
        }
        case "wide":
          chat.classList.toggle("sc-wide");
          return;
        case "close":
          if (!saving) chat.close();
          return;
        case "dismiss":
          panel.close();
          return;
        case "attach":
          inside(chat, "upload").click();
          return;
        case "mention":
          prompt.setRangeText(
            "@/workspace/" + panel.files[Number(key)] + " ",
            prompt.selectionStart,
            prompt.selectionEnd,
            "end",
          );
          panel.close();
          prompt.focus();
          return;
        case "detach":
          draftFiles.splice(Number(key), 1);
          attached();
          return;
        case "interrupt":
          await call("interrupt", { turn_id: session().running });
          return;
        case "older":
          return history(true);
        case "reconnect":
          await reload();
          return history();
        case "send":
          return send();
        case "summaries":
          show(
            "任务依据与交接",
            `<p>${esc(task)} · ${esc(title)}</p>
            <div class="sc-block"><b>原始依据</b><p>任务的最近事件和来源编号通过只读任务工具提供。原文见「事件记录」。</p></div>
            <div class="sc-block"><b>人工确认的交接摘要</b>
            ${data.handoffs.map((h) => `<p>${esc(h.summary)}</p><small>${esc(h.device)} · ${short(h.session_id)} · ${short(h.turn_id)} · ${when(h.created)}</small>`).join("") || "<p>暂无交接</p>"}
            </div>`,
            button("dismiss", "完成", "sc-push sc-primary"),
          );
          return;
        case "handoff":
          show(
            "写入任务交接",
            `<p>确认后，本任务其他设备和会话均可读取摘要，不传递原始对话、文件或权限。</p>
            <textarea data-field="summary" maxlength="1500" rows="5" placeholder="只填写已核实的事实与待办" aria-label="交接摘要"></textarea>`,
            button("dismiss", "取消", "sc-push") + button("confirm-summary:" + key, "确认写入", "sc-primary"),
          );
          return;
        case "confirm-summary":
          if (!pick("summary").trim()) throw new Error("请填写交接摘要。");
          await call("handoff", { summary: pick("summary"), confirmed: true, turn_id: key });
          panel.close();
          await reload();
          return history();
        case "retry":
          return reload(true);
      }
    }

    const listener = { signal: life.signal };
    for (const root of [host, chat, panel]) {
      root.addEventListener(
        "click",
        async (e) => {
          const b = e.target.closest("[data-sc]");
          if (!b || b.disabled || b.dataset.wait || !live()) return;
          b.dataset.wait = "1";
          try {
            await act(b);
          } catch (error) {
            showError(error);
          } finally {
            delete b.dataset.wait;
          }
        },
        listener,
      );
      root.addEventListener(
        "change",
        (e) => {
          const k = e.target.dataset.field;
          if (k === "device") preview();
          if (k === "model") {
            const d = root === panel ? device(pick("device")) : selectedDevice();
            inside(root, "effort").innerHTML = efforts(d, e.target.value, inside(root, "effort").value);
          }
          if (k === "upload") {
            const files = [...draftFiles, ...e.target.files];
            e.target.value = "";
            if (files.length > 5 || files.some((f) => !f.size) || files.reduce((n, f) => n + f.size, 0) > 4194304)
              return showError(new Error("请选择最多 5 个非空文件，合计不超过 4 MiB。"));
            draftFiles = files;
            attached();
            chat.querySelector(".sc-note").textContent = "";
          }
        },
        listener,
      );
    }
    chat.addEventListener(
      "cancel",
      (e) => {
        if (saving) e.preventDefault();
      },
      listener,
    );
    chat.addEventListener(
      "keydown",
      (e) => {
        if (e.isComposing || e.target !== inside(chat, "prompt")) return;
        if (e.key === "Enter" && !e.shiftKey) {
          e.preventDefault();
          chat.querySelector('[data-sc="send"]')?.click();
        }
        if (
          e.key === "@" &&
          !saving &&
          !busy(selectedDevice()) &&
          !/\S$/.test(e.target.value.slice(0, e.target.selectionStart))
        ) {
          e.preventDefault();
          workFiles().catch(showError);
        }
      },
      listener,
    );
    chat.addEventListener(
      "close",
      () => {
        if (chat.open) return;
        stream?.abort();
        chatEpoch++;
        current = null;
        draftFiles = [];
        pending = null;
        chat.replaceChildren();
        chat.classList.remove("sc-wide");
        if (live()) reload().catch(showError);
      },
      listener,
    );
    host.innerHTML = '<p class="sc-empty">正在读取关联会话…</p>';
    reload(true).catch((e) => {
      if (!live()) return;
      host.innerHTML = notice + button("retry", "重试");
      showError(e);
    });
  }
  return { mount, reset };
})();
