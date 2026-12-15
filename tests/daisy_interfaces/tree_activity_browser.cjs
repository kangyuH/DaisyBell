"use strict";

// Offline Chromium regression. Requires Node + playwright. Set
// DAISY_BROWSER_CHANNEL=chrome to use an installed Chrome.
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");
const { chromium } = require("playwright");

function snapshot() {
  const data = {
    permissions: ["reruns"], messages: [], batches: [], members: [], runs: [], receipts: [],
    tasks: [], task_history: [], events: [], sources: [],
  };

  function task(id, parent, created) {
    const t = { id, title: id, parent_id: parent, version: 1, status: "open" };
    data.tasks.push(t);
    data.task_history.push({ ...t, task_id: id, event_id: "seed", created });
    return t;
  }
  task("family-B", null, 1);
  task("B1", "family-B", 1);
  task("family-A", null, 1);
  task("A1", "family-A", 1);
  task("A2", "family-A", 1);

  function message() {
    const seq = data.messages.length + 1;
    const m = { id: "m" + seq, seq, received: seq * 100, platform_ts: seq * 1000,
      chat_id: "fixture", identity: "reader", topic_id: "fixture-topic", text: "Message " + seq };
    data.messages.push(m);
    return m;
  }
  function commit(ids, titles = {}) {
    const m = message();
    m.topic_id = ids.includes("B1") ? "topic-B" : "topic-A";
    const b = { id: "b" + m.seq, anchor: m.id, topic_id: m.topic_id, created: m.received };
    const r = { id: "r" + m.seq, batch_id: b.id, reason: "mention", state: "completed", created: m.received };
    data.batches.push(b);
    data.members.push({ batch_id: b.id, message_id: m.id, position: 0 });
    data.runs.push(r);
    // The batch may finish long after subsequent messages have been ingested.
    const created = m.received + 1001;
    const actions = ids.map((id, i) => {
      const existing = data.tasks.find((row) => row.id === id);
      const t = existing || task(id, "family-B", created);
      if (titles[id]) t.title = titles[id];
      const e = { id: "e" + m.seq + "-" + i, task_id: id, origin: "dispatch", seq: data.events.length + 1,
        kind: existing ? "follow" : "create", created };
      data.events.push(e);
      if (existing) {
        t.version++;
        data.task_history.push({ ...t, task_id: id, event_id: e.id, created });
      } else {
        data.task_history.at(-1).event_id = e.id;
      }
      data.sources.push({ event_id: e.id, message_id: m.id });
      return { ref: e.id, kind: e.kind, event_id: e.id, task_id: id };
    });
    const disposition = actions.length
      ? { message_id: m.id, actions: actions.map((a) => a.ref) }
      : { message_id: m.id, noop: "Acknowledgement only" };
    data.receipts.push({ batch_id: b.id, run_id: r.id, actions, created, dispositions: [disposition] });
  }
  commit(["A1"], { A1: "A1 draft" });
  commit(["B1"]);
  const early = message();
  early.topic_id = "topic-A";
  commit(["A2", "A1"], { A1: "A1 renamed" }); // Opposite to their creation order.
  const original = data.receipts.at(-1);
  data.members.at(-1).position = 1;
  data.members.push({ batch_id: original.batch_id, message_id: early.id, position: 0 });
  original.dispositions.push({ message_id: early.id, noop: "First judgment" });
  commit([]);
  message();             // Ordinary message after the no-op batch.
  for (let i = 0; i < 5; i++) commit(["B1"]);
  commit(["late-child", "B1"]);

  // The no-op in topic A completes just after topic B's next update, even
  // though that update's anchor is still beyond the ordinary-message cursor.
  data.receipts[3].created = data.receipts[4].created + 1;

  // A later rejudgment reuses the original two events. It creates no task
  // versions; latest activity must still belong to B1 and the late child.
  const reuseRun = { id: "reuse", reason: "rerun", batch_id: original.batch_id,
    state: "completed", created: data.receipts.at(-1).created + 10 };
  data.runs.push(reuseRun);
  data.receipts.push({ ...original, run_id: reuseRun.id, created: reuseRun.created + 1,
    actions: original.actions.map((action) => ({ ...action, kind: "reuse" })),
    dispositions: original.dispositions.map(d => d.message_id === early.id
      ? { message_id: early.id, noop: "Revised judgment" } : d) });
  return data;
}

async function check(page) {
  const rows = page.locator("#tree .tree-row");
  const one = (id) => rows.locator('xpath=self::*[@data-task="' + id + '"]');
  const order = () => rows.evaluateAll((elements) => elements.map((e) => e.dataset.task));
  const colors = new Map();
  const heat = async (id, direct, descendant = null) => {
    const row = one(id);
    assert.equal(await row.getAttribute("data-heat"), direct, id + " own activity");
    assert.equal(await row.getAttribute("data-descendant-heat"), descendant, id + " descendant activity");
    const [bar, dot] = await row.evaluate((element) => {
      function color(target, pseudo) {
        if (!target) return null;
        const style = getComputedStyle(target, pseudo);
        return style.content === "none" ? null : style.backgroundColor;
      }
      return [color(element, "::before"), color(element.querySelector(".fold"), "::after")];
    });
    for (const [band, color] of [[direct, bar], [descendant, dot]]) {
      if (!band) assert.equal(color, null, id + " should not be painted");
      else {
        assert.ok(color && color !== "rgba(0, 0, 0, 0)", "visible " + band + " activity");
        if (colors.has(band)) assert.equal(color, colors.get(band), "consistent " + band + " color");
        else colors.set(band, color);
      }
    }
  };
  const label = (id) => one(id).locator(".heat-label").textContent();
  const click = (id) => page.locator("#" + id).click();
  const leftFirst = ["family-A", "A1", "A2", "family-B", "B1"];
  const rightFirst = ["family-B", "B1", "family-A", "A1", "A2"];

  await page.locator("#token").fill("synthetic");
  await page.locator("#signin button").click();
  await page.locator('[data-act="tools"]').click();
  await page.locator('[data-act="review"]').click();
  await page.locator("#workspace").waitFor();
  assert.equal(await page.locator("#tree-time").inputValue(), "latest");
  assert.equal(await page.locator("#next").isDisabled(), true);
  assert.equal(await page.locator('#messages [aria-current="true"]').getAttribute("data-message"), "m12");
  await page.locator("#tree-time").selectOption("history");
  await click("start");
  assert.deepEqual(await order(), rightFirst);
  assert.equal(await rows.locator("xpath=self::*[@data-heat or @data-descendant-heat]").count(), 0);
  await click("next");
  assert.deepEqual(await order(), leftFirst);
  await heat("family-A", null, "current");
  await heat("A1", "current");
  assert.equal(await label("A1"), "本批");

  // Both message actions and batch member dispositions link to the task as
  // it was when this receipt committed. This task is renamed two steps later.
  await page.locator('#messages [data-message="m1"]').click();
  const message = page.locator("#message-dialog");
  const action = message.locator("#message-task");
  assert.equal(await action.getByRole("button", { name: "A1 draft", exact: true }).count(), 1);
  await message.getByRole("tab", { name: "批次消息" }).click();
  const members = message.locator("#batch-messages");
  assert.equal(await members.getByRole("button", { name: "A1 renamed" }).count(), 0);
  await members.getByRole("button", { name: "A1 draft", exact: true }).click();
  const dialog = page.locator("#task-dialog");
  await dialog.getByRole("heading", { name: "A1 draft", exact: true }).waitFor();
  assert.equal(await dialog.getByText("Message 1", { exact: true }).count(), 1);
  assert.equal(await dialog.getByText("Message 4", { exact: true }).count(), 0);
  await dialog.getByRole("button", { name: "查看最新任务详情" }).click();
  await dialog.getByRole("heading", { name: "A1 renamed", exact: true }).waitFor();
  assert.equal(await dialog.getByText("Message 4", { exact: true }).count(), 1);
  await page.mouse.click(4, 4);
  assert.ok(!await dialog.isVisible() && await message.isVisible(), "outside click closes only the top dialog");
  await page.mouse.click(4, 4);
  assert.ok(!await message.isVisible(), "outside click also closes the message dialog");
  await one("A1").locator(".tree-title").click();
  await dialog.getByRole("heading", { name: "A1 renamed", exact: true }).waitFor();
  assert.equal(await dialog.getByText("Message 4", { exact: true }).count(), 1, "tree opens full history while replaying");
  await page.keyboard.press("Escape");
  await click("next");
  assert.deepEqual(await order(), rightFirst);
  await heat("family-B", null, "current");
  await heat("family-A", null, "recent");
  await heat("A1", "recent");

  await click("next");
  assert.deepEqual(await order(), leftFirst, "two siblings share one action step");
  await heat("A1", "current");
  await heat("A2", "current");
  await heat("B1", "recent");
  assert.equal(await label("A2"), "本批");

  // Search and collapse hide the active children; they still rank their branch.
  await page.locator("#filter").fill("family");
  assert.deepEqual(await order(), ["family-A", "family-B"]);
  await page.locator("#filter").fill("");
  await click("fold");
  assert.deepEqual(await order(), ["family-A", "family-B"]);
  await heat("family-A", null, "current");
  await click("fold");
  assert.deepEqual(await order(), leftFirst);

  await click("next");
  assert.deepEqual(await order(), leftFirst, "no-op keeps previous action step");
  assert.equal(await label("A1"), "最近变更");
  await click("mode-message");
  await click("next");
  assert.equal(await page.locator("#position").textContent(), "消息 #6");
  assert.deepEqual(await order(), leftFirst);
  await heat("A1", "current");
  await heat("B1", "recent");
  assert.equal(await label("A1"), "最近变更");

  for (const band of ["recent", "recent", "warm", "warm", "warm", null]) {
    await click("next");
    await heat("A1", band);
    await heat("A2", band);
    await heat("family-A", null, band);
    await heat("B1", "current");
  }
  assert.equal(new Set(colors.values()).size, 3, "current, recent and warm have different rendered colors");
  const finalOrder = ["family-B", "B1", "late-child", "family-A", "A1", "A2"];
  assert.deepEqual(await order(), finalOrder, "newly created sibling shares B1's step");
  await click("prev");
  await heat("A1", "warm");
  assert.equal(await one("late-child").count(), 0, "future task is hidden when stepping back");
  for (let i = 0; i < 7; i++) await click("prev");
  assert.deepEqual(await order(), leftFirst);
  await heat("A1", "current");
  await heat("B1", "recent");
  assert.equal(await label("A1"), "本批");

  await page.locator("#tree-time").selectOption("latest");
  assert.deepEqual(await order(), finalOrder, "latest is independent of historical cursor");
  await heat("B1", "current");
  assert.equal(await label("B1"), "本次");
  await heat("A1", null);
  await page.locator("#tree-time").selectOption("history");
  assert.deepEqual(await order(), leftFirst);
  assert.equal(await one("late-child").count(), 0);
  await heat("family-A", null, "current");
  await click("prev");
  assert.deepEqual(await order(), rightFirst);
  await click("next");
  assert.deepEqual(await order(), leftFirst, "repeating the same step is deterministic");

  await page.locator('#messages [data-message="m3"]').click();
  await message.getByRole("tab", { name: "运行情况" }).click();
  const runs = message.locator("#batch-runs");
  assert.equal(await runs.getByRole("button", { name: "要求重新判断" }).count(), 0, "future batch cannot be rerun at the member cursor");
  await runs.getByRole("button", { name: "跳到批次触发时点" }).click();
  await message.getByRole("tab", { name: "批次消息" }).click();
  assert.match(await members.innerText(), /First judgment/);
  await members.locator('[data-message="m4"]').click();
  await message.getByRole("tab", { name: "运行情况" }).click();
  assert.ok(await runs.getByRole("button", { name: "要求重新判断" }).isVisible());
  const choice = runs.getByRole("combobox", { name: "选择处理记录" });
  await choice.selectOption("reuse");
  await message.getByRole("tab", { name: "批次消息" }).click();
  await members.locator('[data-message="m3"]').click();
  assert.ok(await action.getByText("Revised judgment", { exact: true }).isVisible(), "opening a member preserves its selected rerun");
  await message.getByRole("tab", { name: "运行情况" }).click();
  assert.equal(await choice.inputValue(), "reuse");
}

function contentFixture() {
  const data = snapshot();
  const a1 = data.events.find(e => e.id === "e4-1");
  data.sources.push({ event_id: a1.id, message_id: "m3" });
  const early = data.messages.find(m => m.id === "m3");
  early.sender = "sender-a";
  early.platform_ts = "invalid";
  const later = data.messages.find(m => m.id === "m4");
  later.sender = "sender-b";
  later.platform_ts = new Date(1200 * 1000).toISOString();
  later.text = "Original message\n" + "Long text ".repeat(40) + "End";
  data.display_names = [
    { identity: "reader", chat_id: "fixture", id: "sender-a", name: "Casey" },
    { identity: "reader", chat_id: "fixture", id: "sender-b", name: "Robin" },
  ];
  const records = [
    { id: "work", origin: "work", kind: "follow", created: 1050, body: "Observation recorded",
      evidence: [{kind:"message", ref:"m5", label:"Example reply"}] },
    { id: "custom", origin: "work", kind: "sample-investigation", created: 1050, body: "Verification recorded" },
    { id: "manual", origin: "correction", kind: "correct", created: 1900, supersedes: "work", body: "Corrected the reference" },
  ];
  for (const r of records) data.events.push({ ...r, task_id:"A1", actor:"recorder", seq:data.events.length + 1 });
  data.sources.push({ event_id:"work", message_id:"m5" }, { event_id:"manual", message_id:"m6" });
  data.permissions.push("corrections");
  return data;
}

async function checkContent(page, fixture) {
  await page.locator("#token").fill("synthetic");
  await page.locator("#signin button").click();
  await page.locator('[data-act="tools"]').click();
  await page.locator('[data-act="review"]').click();
  await page.locator("#start").click();
  await page.locator("#next").click();
  await page.locator('#messages [data-message="m1"]').click();
  const message = page.locator("#message-dialog");
  await message.locator("#message-task").getByRole("button", {name:"A1 draft", exact:true}).click();
  const dialog = page.locator("#task-dialog");
  const rows = dialog.locator(".timeline-entry");
  const eventIds = () => rows.evaluateAll(list => list.map(e => e.dataset.event));
  // The work existed at the first receipt. The early m3 and m4 texts did
  // not belong to A1 until its second dispatch event was committed.
  assert.deepEqual(await eventIds(), ["custom", "work", "e1-0"]);
  await dialog.getByRole("button", {name:"查看最新任务详情"}).click();
  assert.deepEqual(await eventIds(), ["manual", "e4-1", "custom", "work", "e1-0", "e4-1"]);
  const early = rows.last(), later = rows.nth(1), work = rows.nth(3);
  assert.equal(await early.locator("b").textContent(), "Casey");
  assert.equal(await later.locator("b").textContent(), "Robin");
  const localDate = async secs => page.evaluate(s => new Date(s * 1000).toLocaleString("zh-CN", {
    hour12:false, timeZone:"Asia/Shanghai",
  }), secs);
  assert.equal(await early.locator(".bubble-head small").textContent(), await localDate(300));
  assert.equal(await later.locator(".bubble-head small").textContent(), await localDate(1200));
  const text = later.locator(".timeline-text");
  const jump = later.getByRole("button", {name: "查看消息 #4 详情"});
  assert.equal(await text.textContent(), fixture.messages.find(m => m.id === "m4").text);
  assert.ok(await text.evaluate(p => !p.closest("a, button") && getComputedStyle(p).textDecorationLine === "none"));
  assert.equal(await jump.getAttribute("data-message"), "m4");
  const box = await jump.boundingBox(), body = await text.boundingBox();
  assert.ok(box.x >= body.x + body.width && box.width >= 40 && box.height >= 40);
  await text.click();
  assert.ok(await dialog.isVisible(), "reading the original does not navigate");
  await page.mouse.move(body.x + 12, body.y + 8);
  await page.mouse.down();
  await page.mouse.move(4, 4, {steps: 6});
  await page.mouse.up();
  assert.ok(await dialog.isVisible(), "dragging from the text onto the backdrop preserves the dialog");
  assert.match(await work.innerText(), /登记于/);
  assert.match(await work.innerText(), /工作记录 · follow/);
  assert.match(await rows.nth(2).innerText(), /sample-investigation/);
  assert.equal(await work.locator('[data-message="m5"]').count(), 1);
  assert.match(await rows.first().innerText(), /人工更正/);
  assert.match(await rows.first().innerText(), /Corrected the reference/);
  assert.match(await rows.first().innerText(), /更正自 work/);
  assert.equal(await rows.first().locator('[data-message="m6"]').count(), 1);
  const dispatch = dialog.locator('.timeline-entry[data-event="e4-1"]');
  assert.equal(await dispatch.getByRole("button", {name:"更正事件归属"}).count(), 1);
  await jump.click();
  assert.equal(await message.getAttribute("data-message"), "m4");
  await page.keyboard.press("Escape");
}

function fragmentFixture() {
  const data = snapshot();
  data.messages[0].text = "A1提交，B1确认，A1复查。";
  data.messages[3].text = "🔔 A2、A1明天交。";
  const shared = { group_id: "split", message_id: "m4", start: 2, end: 10 };
  const rewrite = { ...shared, event_id: "e4-0", mode: "rewrite", text: "A2明天交",
    original_start: null, original_end: null };
  // The original A2 assignment is later corrected to a different task.
  const latest = { id: "move", task_id: "B1", actor: "reviewer", origin: "correction",
    seq: data.events.length + 1, created: 5000, supersedes: rewrite.event_id, body: "Moved" };
  data.events.push(latest);
  data.sources.push({ event_id: latest.id, message_id: "m4" });
  data.fragments = [
    ...[10, 0].map(start => ({ event_id: "e1-0", message_id: "m1", group_id: "literal" + start,
      mode: "extract", text: data.messages[0].text.slice(start, start + 4), start, end: start + 4,
      original_start: start, original_end: start + 4 })),
    rewrite,
    { ...shared, event_id: "e4-1", mode: "extract", text: "A1明天交", original_start: 5, original_end: 10 },
    { ...rewrite, event_id: latest.id },
  ];
  return data;
}

async function checkFragments(page) {
  await page.locator("#token").fill("synthetic");
  await page.locator("#signin button").click();
  await page.locator('[data-act="tools"]').click();
  await page.locator('[data-act="review"]').click();
  const task = page.locator("#task-dialog");
  await page.locator('#tree [data-task="A1"] .tree-title').click();
  assert.deepEqual(await task.locator(".timeline-text").allTextContents(), ["A1明天交", "A1提交", "A1复查"]);
  assert.doesNotMatch(await task.innerText(), /B1确认|A2|拆分改写/);
  await task.locator("summary").first().click();
  await task.locator("mark").waitFor();
  assert.equal(await task.locator("mark").textContent(), "A1明天交", "Unicode code point offset");
  await page.keyboard.press("Escape");
  await page.locator('#tree [data-task="A2"] .tree-title').click();
  assert.equal(await task.locator(".timeline-entry").count(), 0, "superseded ownership is historical");
  await page.keyboard.press("Escape");

  await page.locator("#rewrites").click();
  const audit = page.locator("#rewrite-dialog");
  assert.equal(await audit.locator(".rewrite-group").count(), 1, "extract-only and reuse add no groups");
  assert.equal(await audit.locator("mark").textContent(), "A2、A1明天交");
  assert.deepEqual(await audit.locator(".history p").allTextContents(), ["A2明天交", "A1明天交", "A2明天交"]);
  assert.equal(await audit.locator(".replaced").count(), 1);
  await audit.locator("#rewrite-search").fill("A1复查");
  assert.equal(await audit.locator(".rewrite-group").count(), 0);
  await audit.locator("#rewrite-search").fill("A2明天交");
  await audit.getByRole("button", {name:"A2", exact:true}).click();
  assert.equal(await task.locator(".timeline-text").textContent(), "A2明天交");
  assert.ok(await task.getByText("拆分改写", { exact:true }).isVisible());
  assert.doesNotMatch(await task.innerText(), /A1明天交/);
  await task.locator("summary").first().click();
  await task.locator("mark").waitFor();
  assert.equal(await task.locator("mark").textContent(), "A2、A1明天交");
  await page.keyboard.press("Escape");
  await audit.getByRole("button", {name:/查看后续/}).click();
  assert.equal(await task.getAttribute("data-task"), "B1");
  assert.equal(await task.locator('[data-event="move"] .timeline-text').textContent(), "A2明天交");
  await page.keyboard.press("Escape");
  await page.setViewportSize({ width: 390, height: 844 });
  assert.ok(await audit.locator("#rewrite-content").evaluate(box => box.scrollWidth <= box.clientWidth));
  await audit.getByRole("button", {name:"批次与运行"}).click();
  assert.equal(await page.locator("#batch-runs select").inputValue(), "r4");
  await page.keyboard.press("Escape");
  await audit.getByRole("button", {name:"查看会话"}).click();
  assert.equal(await page.locator("#message-dialog").getAttribute("data-message"), "m4");
}

async function main() {
  const browser = await chromium.launch({ channel: process.env.DAISY_BROWSER_CHANNEL });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(4000);
    const assets = path.resolve(__dirname, "../../daisy_ui");
    let fixture = snapshot();
    const requests = [], errors = [];
    page.on("pageerror", (e) => errors.push(e.message));
    await page.route("**/*", async (route) => {
      const req = route.request(), u = new URL(req.url());
      assert.equal(u.origin, "http://daisy.test");
      assert.equal(req.method(), "GET", "fixture is read-only");
      const files = { "/": ["index.html", "text/html"], "/ui/app.css": ["app.css", "text/css"], "/ui/app.js": ["app.js", "text/javascript"] };
      if (files[u.pathname]) {
        const [file, contentType] = files[u.pathname];
        return route.fulfill({ contentType, body: await fs.readFile(path.join(assets, file)) });
      }
      requests.push(u.pathname);
      if (u.pathname === "/api/projects") return route.fulfill({ json: { projects: [{ id: "fixture" }] } });
      if (u.pathname === "/api/projects/fixture/snapshot") return route.fulfill({ json: fixture });
      throw new Error("unexpected fixture URL " + u.pathname);
    });
    await page.goto("http://daisy.test/");
    await check(page);
    assert.deepEqual(requests, ["/api/projects", "/api/projects/fixture/snapshot"]);
    fixture = contentFixture();
    await page.reload();
    await checkContent(page, fixture);
    fixture = fragmentFixture();
    await page.reload();
    await checkFragments(page);
    assert.deepEqual(errors, []);
    console.log("Tree activity browser regression passed on Chromium " + browser.version());
  } finally {
    await browser.close();
  }
}
main().catch((e) => { console.error(e); process.exitCode = 1; });
