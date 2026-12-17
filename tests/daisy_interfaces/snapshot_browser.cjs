"use strict";

// Intercept every request. The projects deliberately share task IDs.
const assert = require("node:assert/strict");
const path = require("node:path");
const { chromium } = require("playwright");

async function run(page) {
  const assets = { "/": "index.html", "/ui/app.js": "app.js", "/ui/app.css": "app.css" };
  const revisions = { a: 0, b: 3 }, requests = [];
  let duringRead = false;
  await page.route("**/*", async route => {
    const url = new URL(route.request().url());
    assert.equal(url.origin, "https://snapshot.test");
    if (assets[url.pathname])
      return route.fulfill({ path: path.resolve(__dirname, "../../daisy_ui", assets[url.pathname]) });
    assert.equal(route.request().headers().authorization, "Bearer fixture");
    if (url.pathname === "/api/projects")
      return route.fulfill({ json: { projects: [{ id: "a" }, { id: "b" }] } });
    const [, , , project, resource] = url.pathname.split("/");
    requests.push(project + "/" + resource);
    const revision = revisions[project], dispatcher = { revision, can_write: false };
    if (resource === "dispatcher") return route.fulfill({ json: dispatcher });
    assert.equal(resource, "snapshot");
    if (duringRead) {
      revisions[project]++;
      duringRead = false;
    }
    const task = { id: "one", title: project + revision, version: 1 };
    return route.fulfill({ json: {
      project, permissions: ["read"], dispatcher, tasks: [task], display_names: [],
      messages: [{ id: "m", seq: 1, text: task.title, chat_id: "room", identity: "bot", received: 1 }],
      task_history: [{ ...task, task_id: task.id, created: 1, event_id: "seed" }],
    } });
  });

  // Drive the actual status callback without racing the wall clock.
  await page.addInitScript(() => {
    window.setInterval = callback => { window.tick = callback; };
  });
  const poll = () => page.evaluate(() => window.tick());
  async function select(id) {
    await page.click('[data-act="project"]');
    await page.click('[data-act="choose:' + id + '"]');
  }
  const title = page.locator("#reader h2");
  await page.goto("https://snapshot.test");
  await page.fill("#token", "fixture");
  await page.click("#signin button");
  await title.waitFor();
  await poll();
  await poll();
  assert.deepEqual(requests.splice(0), ["a/snapshot", "a/dispatcher", "a/dispatcher"]);

  await select("b");
  await title.getByText("b3").waitFor();
  await poll();
  await poll();
  assert.deepEqual(requests.splice(0), ["b/snapshot", "b/dispatcher", "b/dispatcher"]);

  // Change once after display, then again while the replacement snapshot is read.
  revisions.b++;
  duringRead = true;
  await poll();
  assert.equal(await title.textContent(), "b4");
  await poll();
  assert.equal(await title.textContent(), "b5");
  await poll();
  assert.deepEqual(requests.splice(0), ["b/dispatcher", "b/snapshot", "b/dispatcher", "b/snapshot", "b/dispatcher"]);

  async function review(expected) {
    await page.click('[data-act="tools"]');
    await page.click('[data-act="review"]');
    assert.equal(await page.locator("#tree .tree-title").getAttribute("aria-label"), expected);
    assert.equal(await page.locator("#messages .bubble-text").textContent(), expected);
    await page.click("#back-reader");
  }
  await review("b5");
  await select("a");
  await title.getByText("a0").waitFor();
  await review("a0");
  requests.length = 0;

  for (const failure of [false, true]) {
    let hold;
    const pending = new Promise(resolve => { hold = resolve; });
    await page.route("**/b/snapshot", route => hold(route), { times: 1 });
    await select("b");
    const delayed = await pending;
    assert.equal(await title.count(), 0);
    await poll();
    await page.selectOption("#project", "a");
    await title.getByText("a0").waitFor();
    const response = page.waitForResponse("**/b/snapshot");
    if (failure) await delayed.fulfill({ status: 503, json: { message: "B failed" } });
    else await delayed.fallback();
    await (await response).finished();
    await page.evaluate(() => new Promise(requestAnimationFrame));
    assert.equal(await title.textContent(), "a0");
    assert.equal(await page.locator("#toast").textContent(), "");
    await poll();
  }
  assert.equal(requests.filter(r => r === "a/snapshot").length, 2);
}

async function main() {
  const browser = await chromium.launch({ channel: process.env.DAISY_BROWSER_CHANNEL });
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(5000);
    const errors = [];
    page.on("pageerror", e => errors.push(e.message));
    await run(page);
    assert.deepEqual(errors, []);
    console.log("Snapshot revisions, polling and project isolation verified.");
  } finally {
    await browser.close();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
