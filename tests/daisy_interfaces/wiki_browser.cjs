"use strict";

// Run via python3 -m acceptance.wiki_example --browser, using an actual service snapshot.
const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const path = require("node:path");
const fs = require("node:fs");
const { data, pages, ids } = JSON.parse(fs.readFileSync(0, "utf8"));
const root = path.resolve(__dirname, "../../daisy_ui");
const origin = "https://review.test";
const [may] = ids[0], [repair, corpus] = ids[1], [juneRepair] = ids[5];

async function run(page) {
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await page.route("**/*", async (route) => {
    const req = route.request(), url = new URL(req.url());
    assert.equal(url.origin, origin);
    assert.equal(req.method(), "GET");
    const staticFiles = { "/": "index.html", "/ui/app.js": "app.js", "/ui/app.css": "app.css" };
    if (staticFiles[url.pathname])
      return route.fulfill({ path: path.join(root, staticFiles[url.pathname]) });
    assert.equal(req.headers().authorization, "Bearer fixture");
    if (url.pathname === "/api/projects")
      return route.fulfill({ json: { projects: [{ id: "atlas", title: "图册编辑部" }] } });
    if (url.pathname.endsWith("/dispatcher")) return route.fulfill({ json: data.dispatcher });
    if (url.pathname.endsWith("/display-names")) return route.fulfill({ json: { entries: [] } });
    if (url.pathname.endsWith("/snapshot")) return route.fulfill({ json: data });
    const wiki = url.pathname.split("/wiki/");
    assert.equal(wiki[0], "/api/projects/atlas/runs/" + data.runs[1].id);
    const index = ["read/0", "read/4096"].indexOf(wiki[1]);
    assert.notEqual(index, -1);
    return route.fulfill({ json: pages[index] });
  });

  const $ = (selector) => page.locator(selector);
  const action = (op) => $('[data-act="' + op + '"]:visible').first().click();
  const visible = async () => $("#outline [data-act^='pick:']").evaluateAll(
    (rows) => rows.map((b) => b.dataset.act.slice(5)).sort());
  const pick = (id) => $("#outline #node-" + id).click();
  await page.goto(origin);
  await $("#token").fill("fixture");
  await $("#signin button").click();
  await action("facet:delivery");
  await $("#facet-choice").selectOption("2026-05");
  assert.deepEqual(await visible(), [may, repair].sort());
  await pick(repair);
  assert.match(await $(".breadcrumbs").innerText(), /五月图册/);
  const eventIds = () => $("#paper .entry").evaluateAll((rows) => rows.map((e) => e.id));
  const first = await eventIds();
  assert.equal(first.length, 3);
  assert.match(await $("#paper").innerText(), /补齐并逐页核对/);
  assert.doesNotMatch(await $("#paper").innerText(), /另做一套/);
  const proof = $("details.knowledge-evidence").filter({ hasText: "建项依据" }).first();
  await proof.locator("summary").click();
  assert.match(await proof.innerText(), /第 2 批/);
  assert.match(await proof.innerText(), /依据与领域 · OCR/);
  await proof.locator('[data-wiki-page="read"]').click();
  await page.getByText("继续读取正文").click();
  await page.waitForFunction(() => document.querySelector("#wiki-content pre").textContent.length > 4096);
  assert.equal(await $("#wiki-content pre").textContent(), pages.map((p) => p.page.body).join(""));
  assert.equal(await $("#wiki-content b").count(), 0);
  await $("#wiki-close").click();
  await action("facet:domain");
  await $("#facet-choice").selectOption("atlas/read");
  assert.deepEqual(await visible(), [repair, corpus, juneRepair].sort());
  await pick(repair);
  assert.deepEqual(await eventIds(), first);
  await pick(corpus);
  assert.equal((await eventIds()).length, 1);
  assert.match(await $("#paper").innerText(), /另做一套/);
  await action("tab:info");
  assert.match(await $("#paper").innerText(), new RegExp(corpus));
  assert.doesNotMatch(await $("#paper").innerText(), /上级任务/);
  await page.keyboard.press("Control+k");
  await $("#query").fill("识字");
  assert.equal(await $("#hits [data-act^='hit:']").count(), 3);
  await page.keyboard.press("Escape");
  await action("facet:tree");
  assert.equal(await $(".facet-result").count(), 0);
  await action("view:messages");
  await $("#inbox .knowledge-evidence summary").first().click();
  assert.match(await $("#inbox").innerText(), /只借鉴方法|指代不明/);
  await action("view:tasks");
  await page.setViewportSize({ width: 390, height: 780 });
  if (await $("#reader").isVisible()) await action("close");
  await action("facet:delivery");
  await $("#facet-choice").selectOption("2026-05");
  await pick(repair);
  assert.deepEqual(await eventIds(), first);
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
  assert.deepEqual(errors, []);
}

(async () => {
  const browser = await chromium.launch({ channel: process.env.DAISY_BROWSER_CHANNEL });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 820 } });
    page.setDefaultTimeout(6000);
    await run(page);
    console.log("Wiki, aliases, periods, identity and original event lines verified.");
  } finally {
    await browser.close();
  }
})().catch((e) => { console.error(e); process.exitCode = 1; });
