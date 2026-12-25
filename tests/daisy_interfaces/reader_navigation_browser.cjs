"use strict";

// Exercise the daily reader against an isolated project. Never send live requests.
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");
const { chromium } = require("playwright");

const origin = "https://reader.test";
const at = (minute) => Date.UTC(2026, 0, 15, 0, minute) / 1000;
const message = (i) => ({
  id: "m" + i, seq: i + 1, text: "Message " + i, sender: "Tester",
  identity: "bot", chat_id: "room", topic_id: "thread", received: at(i), platform_ts: at(i),
});

function fixture() {
  const tasks = [
    ["outside"], ["root"], ["format", "root"], ["audit", "root"], ["interval", "audit"],
    ["channel", "audit"], ["extra", "channel"], ["dedup", "channel"], ["leaf", "dedup"], ["destination"],
  ].map(([id, parent_id]) => ({ id, title: "Task " + id, parent_id, version: 1 }));
  const messages = Array.from({ length: 125 }, (_, i) => message(i));
  // Message sequence differs from the time shown on the original.
  messages[122].platform_ts = at(120) + 10;
  const events = [];
  function append(task_id, minute, fields = {}) {
    const seq = events.length + 1;
    const event = {
      seq, task_id, id: "e" + seq, origin: "work", actor: "Tester", created: at(minute),
      body: "Update " + minute, ...fields,
    };
    events.push(event);
    return event.id;
  }
  for (let n = 20; n < 60; n++) append("leaf", n);
  append("outside", 80);
  const delayed = append("leaf", 100, { origin: "dispatch" });
  const data = {
    // Pair the revision with the snapshot so the fallback poll cannot redraw mid-interaction.
    dispatcher: { revision: 1, can_write: false },
    permissions: ["read"], tasks, messages, events, notes: [], display_names: [],
    sources: [{ event_id: delayed, message_id: "m0" }],
    task_history: tasks.map(t => ({ ...t, task_id: t.id, created: at(-1), event_id: "seed" })),
  };
  return { data, append, delayed };
}

async function intercept(page, data) {
  const files = {
    "/": ["index.html", "text/html"],
    "/ui/app.js": ["app.js", "text/javascript"],
    "/ui/app.css": ["app.css", "text/css"],
  };
  await page.route("**/*", async route => {
    const req = route.request(), url = new URL(req.url());
    assert.equal(url.origin, origin);
    assert.equal(req.method(), "GET");
    if (files[url.pathname]) {
      const [file, contentType] = files[url.pathname];
      const body = await fs.readFile(path.resolve(__dirname, "../../daisy_ui", file));
      return route.fulfill({ contentType, body });
    }
    assert.equal(req.headers().authorization, "Bearer fixture");
    if (url.pathname === "/api/projects")
      return route.fulfill({ json: { projects: [{ id: "demo" }, { id: "second" }] } });
    if (url.pathname === "/api/projects/second/snapshot") {
      const next = fixture().data;
      next.tasks.find(t => t.id === "leaf").title = "Separate project";
      for (const msg of next.messages.slice(0, -1)) msg.text = "Long record. ".repeat(30);
      return route.fulfill({ json: next });
    }
    if (url.pathname.endsWith("/dispatcher"))
      return route.fulfill({ json: { revision: 1, can_write: false } });
    assert.equal(url.pathname, "/api/projects/demo/snapshot");
    return route.fulfill({ json: data });
  });
}

async function bottom(panel) {
  await panel.page().waitForFunction(el =>
    el.scrollHeight > el.clientHeight + 100 &&
    el.scrollHeight - el.clientHeight - el.scrollTop < 2, await panel.elementHandle());
}

const y = panel => panel.evaluate(el => el.scrollTop);
async function backread(panel) {
  await panel.evaluate(el => { el.scrollTop = 360; });
  assert.equal(await y(panel), 360);
}

async function adjust(page, id, delta) {
  const control = page.locator("#" + id + "-split");
  assert.equal(await control.getAttribute("role"), "separator");
  const box = await control.boundingBox();
  const x = box.x + box.width / 2, y = box.y + box.height / 2;
  await page.mouse.move(x, y);
  await page.mouse.down();
  await page.mouse.move(x + delta, y, { steps: 6 });
  await page.mouse.up();
}

async function run(page) {
  const { data, append, delayed } = fixture();
  await intercept(page, data);
  await page.clock.setFixedTime(new Date(at(240) * 1000));
  const $ = s => page.locator(s);
  const action = name => $('[data-act="' + name + '"]:visible').first();
  const click = name => action(name).click();
  const tree = name => $('#outline [data-act="' + name + '"]');
  const pick = id => tree("pick:" + id).click();
  const fold = id => tree("fold:" + id).click();
  const expanded = id => tree("fold:" + id).getAttribute("aria-expanded");
  const width = async selector => (await $(selector).boundingBox()).width;
  const paper = $("#paper"), feed = $("#feed");
  async function signIn() {
    await $("#token").fill("fixture");
    await $("#signin button").click();
    await $("#outline").waitFor();
  }
  async function sync() {
    const previous = await action("tools").elementHandle();
    await click("tools");
    await click("sync");
    await previous.waitForElementState("hidden");
  }
  async function rootOrder(...expected) {
    const order = await $('#outline [data-act^="pick:"]').evaluateAll(buttons =>
      buttons.map(b => b.dataset.act.slice(5)).filter(id => ["root", "outside", "destination"].includes(id)));
    assert.deepEqual(order, expected);
  }
  await page.goto(origin);
  await signIn();

  // A late classification advances the branch without moving its old original below newer work.
  await rootOrder("root", "outside", "destination");
  assert.equal(await $("#reader h2").textContent(), "Task leaf");
  const entries = $("#paper .entry .entry-text");
  assert.equal(await entries.first().textContent(), "Message 0");
  assert.equal(await entries.last().textContent(), "Update 59");
  await bottom(paper);
  append("leaf", 101);
  await sync();
  assert.equal(await entries.last().textContent(), "Update 101");
  await bottom(paper);
  await backread(paper);
  append("leaf", 102);
  await sync();
  assert.equal(await y(paper), 360);
  await click("latest");
  await bottom(paper);
  await backread(paper);
  await click("tab:info");
  await click("tab:events");
  assert.equal(await y(paper), 360);

  // Select an ancestor in the compact path, then drill back in without reopening grandchildren.
  assert.equal(await $("#outline .task-path").count(), 1);
  await pick("audit");
  assert.equal(await expanded("audit"), "true");
  assert.equal(await expanded("channel"), "false");
  assert.equal(await tree("pick:dedup").count(), 0);
  assert.ok(await tree("pick:interval").isVisible());
  assert.equal(await $("#reader h2").textContent(), "Task audit");
  assert.equal(await $("#node-root .stamp").textContent(), "09:42");
  assert.equal(await $("#node-audit .stamp").textContent(), "09:42");
  await pick("channel");
  assert.equal(await expanded("dedup"), "false");
  assert.equal(await tree("pick:leaf").count(), 0);
  await fold("dedup");
  assert.ok(await tree("pick:leaf").isVisible());
  await fold("dedup");
  await tree("reveal-path:root").first().click();
  await fold("dedup");
  await pick("leaf");
  assert.equal(await $("#outline .task-path").count(), 1, "temporary reveal must not pin the ancestors");
  await tree("pick:audit").press("Enter");
  assert.equal(await expanded("channel"), "false");

  // Reorder on a note, parent-only work, session, task version and both ends of a correction.
  data.notes.push({ id: "n", kind: "task", target_id: "outside", body: "Note", created: at(103) });
  await sync();
  await rootOrder("outside", "root", "destination");
  append("root", 104);
  await sync();
  await rootOrder("root", "outside", "destination");
  data.tasks.find(t => t.id === "outside").agent_sources = [
    { actor: "Tester", source_agent: "sample", session_id: "session", created: at(105) },
  ];
  await sync();
  await rootOrder("outside", "root", "destination");
  const task = data.tasks.find(t => t.id === "audit");
  task.title = "Renamed";
  task.version++;
  data.task_history.push({ ...task, task_id: task.id, event_id: "rename", created: at(106) });
  await sync();
  await rootOrder("root", "outside", "destination");
  append("outside", 107);
  await sync();
  await rootOrder("outside", "root", "destination");
  const move = append("destination", 108, { origin: "correction", supersedes: delayed });
  data.sources.push({ event_id: move, message_id: "m0" });
  await sync();
  assert.equal(await $("#node-root .stamp").textContent(), "09:48");
  assert.equal(await $("#node-destination .stamp").textContent(), "09:48");

  data.notes.push({ id: "n2", kind: "event", target_id: move, created: at(109) });
  await sync();
  await rootOrder("destination", "root", "outside");
  data.notes.push({ id: "n3", kind: "message", target_id: "m0", created: at(110) });
  await sync();
  assert.equal(await $("#node-destination .stamp").textContent(), "09:50");
  assert.equal(await $("#node-root .stamp").textContent(), "09:48");
  const moved = data.tasks.find(t => t.id === "format");
  moved.parent_id = "outside";
  moved.version++;
  data.task_history.push({ ...moved, task_id: moved.id, event_id: "move", created: at(111) });
  await sync();
  assert.equal(await $("#node-root .stamp").textContent(), "09:51");
  assert.equal(await $("#node-outside .stamp").textContent(), "09:51");
  await rootOrder("outside", "root", "destination");

  await click("view:messages");
  const posts = $("#feed .post .entry-text");
  assert.equal(await posts.count(), 100);
  assert.equal(await posts.first().textContent(), "Message 25");
  assert.deepEqual((await posts.allTextContents()).slice(-4),
    ["Message 122", "Message 121", "Message 123", "Message 124"]);
  await bottom(feed);
  await feed.evaluate(el => { el.scrollTop = 0; });
  const first = $("#msg-m25");
  const before = (await first.boundingBox()).y;
  await click("more");
  assert.equal(await posts.first().textContent(), "Message 0");
  assert.equal(await posts.count(), 125);
  assert.ok(Math.abs((await first.boundingBox()).y - before) < 2, "prepending preserves the visible record");
  await backread(feed);
  data.messages.push(message(125));
  await sync();
  assert.equal(await y(feed), 360);
  await click("view:tasks");
  await click("view:messages");
  assert.equal(await y(feed), 360);
  await click("latest");
  await bottom(feed);
  data.messages.push(message(126));
  await sync();
  assert.equal(await posts.last().textContent(), "Message 126");
  await bottom(feed);

  // A search result outside the latest page must stay visible, including on refresh.
  async function oldest() {
    await page.keyboard.press("Control+k");
    await $("#query").fill("Message 0");
    await $("#query").press("Enter");
    const found = $("#feed .located");
    assert.equal(await found.getAttribute("id"), "msg-m0");
    assert.equal(await posts.count(), 100);
    assert.ok(await found.evaluate(el => {
      const row = el.getBoundingClientRect(), box = el.parentElement.getBoundingClientRect();
      return row.top >= box.top - 1 && row.bottom <= box.bottom + 1;
    }));
  }
  await oldest();
  await sync();
  assert.equal(await posts.first().textContent(), "Message 0");
  assert.equal(await posts.last().textContent(), "Message 99");
  await click("newer");
  assert.equal(await posts.count(), 127);
  await oldest();
  await click("latest");
  await bottom(feed);
  assert.equal(await posts.last().textContent(), "Message 126");
  assert.equal(await $("#feed .located").count(), 0);

  // Project changes clear even identically named message, feed and task positions.
  await click("channel:0");
  await backread(feed);
  await click("project");
  await click("choose:second");
  await $("#reader h2").getByText("Separate project").waitFor();
  await bottom(paper);
  await click("view:messages");
  await bottom(feed);
  assert.equal(await posts.count(), 100);
  assert.equal(await posts.last().textContent(), "Message 124");

  // Layout preferences belong to the current browser. Each pane has its own width.
  const light = await $("#daily").evaluate(el => getComputedStyle(el).backgroundColor);
  await click("tools");
  assert.ok(await action("theme").locator("svg").isVisible());
  await click("theme");
  assert.equal(await $("html").getAttribute("data-theme"), "dark");
  assert.equal(await $("#daily").evaluate(el => getComputedStyle(el).backgroundColor), "rgb(0, 0, 0)");
  const mailDefault = await width("#channels");
  // Reflowing long messages must not break live following, even across the mobile breakpoint.
  await adjust(page, "mailbox", 180);
  await bottom(feed);
  const mail = await width("#channels");
  assert.ok(Math.abs(mail - mailDefault - 180) < 2);
  await page.setViewportSize({ width: 375, height: 760 });
  await bottom(feed);
  await page.setViewportSize({ width: 1440, height: 820 });
  await bottom(feed);
  await click("view:tasks");
  const board = await width("#catalog");
  await adjust(page, "board", -85);
  assert.ok(Math.abs(await width("#catalog") - board + 85) < 2);
  await $("#board-split").press("ArrowRight");
  const changed = await width("#catalog");
  assert.ok(changed > board - 85 && changed < board);
  await page.reload();
  assert.equal(await $("html").getAttribute("data-theme"), "dark");
  await signIn();
  assert.ok(Math.abs(await width("#catalog") - changed) < 2);
  await $("#board-split").dblclick();
  assert.ok(Math.abs(await width("#catalog") - board) < 2);
  await $("#board-split").press("Home");
  assert.equal(await width("#catalog"), 300);
  await $("#board-split").press("End");
  assert.ok((await width("#catalog")) <= (await width("#board")) * 0.47 + 1);
  await $("#board-split").press("Enter");
  assert.ok(Math.abs((await width("#catalog")) - board) < 2);
  await click("wide");
  assert.ok(await $("#board-split").isHidden());
  await click("wide");
  await click("view:messages");
  assert.ok(Math.abs(await width("#channels") - mail) < 2);
  await click("tools");
  assert.ok(await action("theme").locator("svg circle").isVisible(), "light mode action shows a sun");
  await click("theme");
  assert.equal(await $("#daily").evaluate(el => getComputedStyle(el).backgroundColor), light);
  await page.setViewportSize({ width: 375, height: 760 });
  assert.ok(await $("#mailbox-split").isHidden());
  await click("view:tasks");
  assert.ok(await $("#board-split").isHidden());
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
}

async function main() {
  const browser = await chromium.launch({ channel: process.env.DAISY_BROWSER_CHANNEL });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 820 } });
    page.setDefaultTimeout(5000);
    const errors = [];
    page.on("pageerror", e => errors.push(e.message));
    await run(page);
    assert.deepEqual(errors, []);
    console.log("Reader activity, hierarchy, scrolling, theme and split panes verified.");
  } finally {
    await browser.close();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
