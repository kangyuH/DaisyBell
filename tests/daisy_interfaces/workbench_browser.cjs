"use strict";

// Read-only browser acceptance for a running Daisy service. Choose a test project
// containing a completed batch with two source messages and a linked task.
// Requires Node + playwright. Set DAISY_UI_URL, DAISY_UI_PROJECT and either
// DAISY_UI_TOKEN_FILE or DAISY_UI_TOKEN. Use DAISY_BROWSER_CHANNEL=chrome
// for an installed Chrome, or omit it to use Playwright Chromium.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const { chromium } = require("playwright");

function config() {
  const endpoint = new URL(process.env.DAISY_UI_URL || "http://127.0.0.1:8090");
  const local = ["127.0.0.1", "[::1]", "localhost"].includes(endpoint.hostname);
  assert.ok(endpoint.protocol === "https:" || (endpoint.protocol === "http:" && local), "TLS or loopback required");
  const token = process.env.DAISY_UI_TOKEN_FILE
    ? fs.readFileSync(process.env.DAISY_UI_TOKEN_FILE, "utf8").trim()
    : (process.env.DAISY_UI_TOKEN || "").trim();
  assert.ok(token && process.env.DAISY_UI_PROJECT, "missing UI test identity or project");
  return { origin: endpoint.origin, project: process.env.DAISY_UI_PROJECT, token };
}

const panes = ["tree", "chat", "record"];
const headings = ["任务树", "原始消息", "消息与处理"];
let stage = "configuration";

async function desktopLayout(page) {
  const boxes = await Promise.all(panes.map((pane) => page.locator("#" + pane + "-pane").boundingBox()));
  assert.ok(boxes.every((box) => box && box.width > 160 && box.height > 300), "pane dimensions");
  const totalWidth = boxes.reduce((sum, box) => sum + box.width, 0);
  for (let i = 0; i < panes.length; i++) {
    const nominal = [0.27, 0.36, 0.37][i];
    assert.ok(Math.abs(boxes[i].width / totalWidth - nominal) < 0.045, "pane proportion");
  }
  for (let i = 0; i < boxes.length - 1; i++) {
    assert.ok(Math.abs(boxes[i].y - boxes[i + 1].y) <= 2, "aligned desktop panes");
    assert.ok(boxes[i].x + boxes[i].width <= boxes[i + 1].x + 1, "separate desktop columns");
  }
  for (let i = 0; i < panes.length; i++) {
    assert.ok(await page.locator("#" + panes[i] + "-pane").getByRole("heading", {name:headings[i],exact:true}).isVisible(), "pane heading");
  }
  return boxes.map((box) => Math.round(box.width));
}

async function checkedMessage(page) {
  return page.evaluate(() => {
    const selected = document.querySelector('#messages [data-message][aria-current="true"]');
    return selected?.dataset.message ?? null;
  });
}

async function sameSelection(page) {
  await page.waitForFunction(() => {
    const id = document.querySelector('#messages [data-message][aria-current="true"]')?.dataset.message;
    return Boolean(id && document.querySelector("#detail")?.dataset.message === id);
  });
  return checkedMessage(page);
}

async function mobileLayout(page) {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.locator('#chat-pane').waitFor({state:"visible"});
  for (const active of ["chat", "tree", "record", "chat"]) {
    const tab = page.locator('button[data-pane="' + active + '"]');
    await tab.click();
    for (const pane of panes) {
      assert.equal(await page.locator("#" + pane + "-pane").isVisible(), pane === active, "mobile pane selection");
    }
    assert.equal(await tab.getAttribute("aria-pressed"), "true", "active mobile tab");
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), "mobile overflow");
  }
}

async function main() {
  const env = config();
  const opts = process.env.DAISY_BROWSER_CHANNEL ? {channel:process.env.DAISY_BROWSER_CHANNEL} : {};
  const browser = await chromium.launch({headless:true, ...opts});
  try {
    const context = await browser.newContext({viewport:{width:1440,height:900}});
    const page = await context.newPage();
    page.setDefaultTimeout(8000);
    const faults = [];
    page.on("pageerror", () => faults.push("script error"));
    page.on("response", r => {
      // A checkout without the private deployment directory returns 404 for optional display names.
      const missingDirectory = r.status() === 404 && new URL(r.url()).pathname.endsWith("/display-names");
      if (r.url().startsWith(env.origin + "/") && r.status() >= 400 && !missingDirectory)
        faults.push("request failure " + r.status());
    });
    stage = "sign in";
    await page.goto(env.origin);
    assert.equal(new URL(page.url()).origin, env.origin, "unexpected sign-in origin");
    await page.locator("#token").fill(env.token);
    await page.locator("#signin button").click();
    await page.locator("#workspace").waitFor();
    const project = page.locator("#project");
    if (await project.inputValue() !== env.project) {
      const ready = page.waitForResponse(r => new URL(r.url()).pathname === "/api/projects/" + encodeURIComponent(env.project) + "/snapshot" && r.ok());
      await project.selectOption(env.project);
      await ready;
    }
    const response = await context.request.get(env.origin + "/api/projects/" + encodeURIComponent(env.project) + "/snapshot", {headers:{Authorization:"Bearer " + env.token}, maxRedirects:0});
    assert.ok(response.ok(), "snapshot permissions");
    const snap = await response.json();
    assert.ok(snap.messages.length >= 2 && snap.sources.length && snap.batches.length, "fixture lacks a completed sourced batch");
    stage = "desktop three columns";
    const widths = await desktopLayout(page);

    stage = "message and batch navigation";
    await page.locator("#mode-message").click();
    await page.locator("#start").click();
    assert.equal(await page.locator("#scrub").inputValue(), "0", "initial replay position");
    assert.equal(await page.locator("#prev").isDisabled(), true, "initial boundary");
    assert.equal(await checkedMessage(page), null, "initial state has no selected message");
    await page.locator("#end").click();
    assert.equal(await page.locator("#next").isDisabled(), true, "last boundary");
    const old = await sameSelection(page);
    const step = Number(await page.locator("#scrub").inputValue()) > 1 ? "#prev" : "#next";
    await page.locator(step).click();
    const moved = await sameSelection(page);
    assert.notEqual(moved, old, "move to another original message");
    const pre = snap.members.find(member => {
      const own = snap.batches.find(b => b.id === member.batch_id);
      return own && member.message_id !== own.anchor && snap.sources.some(src => src.message_id === member.message_id);
    });
    assert.ok(pre, "fixture must contain an earlier source member in a batch");
    const position = snap.messages.findIndex(m => m.id === pre.message_id) + 1;
    await page.locator("#scrub").evaluate((slider, v) => {
      slider.value = String(v);
      slider.dispatchEvent(new Event("input", {bubbles:true}));
    }, position);
    assert.equal(await sameSelection(page), pre.message_id);
    await page.locator("#record-pane").getByRole("heading", {name:"截至本步尚待判断"}).waitFor();
    await page.locator("#record-pane").getByRole("button", {name:"查看后续处置批"}).click();
    assert.equal(await page.locator("#mode-batch").getAttribute("aria-pressed"), "true");
    let anchor = await sameSelection(page);
    const bid = await page.locator("#detail").getAttribute("data-batch");
    const batch = snap.batches.find(b => b.id === bid);
    const trigger = snap.messages.find(m => m.id === batch?.anchor);
    assert.ok(trigger && snap.members.some(m => m.batch_id === bid && m.message_id === anchor), "batch owns the selected message");
    assert.ok((await page.locator("#position").textContent()).endsWith("#" + trigger.seq), "batch timeline is at its trigger");

    stage = "message to task";
    const sourced = new Set(snap.sources.map(edge => edge.message_id));
    for (const direction of ["#next", "#prev"]) {
      for (let i = 0; !sourced.has(anchor) && i < snap.batches.length; i++) {
        if (!(await page.locator(direction).isEnabled())) break;
        await page.locator(direction).click();
        anchor = await sameSelection(page);
      }
    }
    const sourceEvents = new Set(snap.sources.filter(x => x.message_id === anchor).map(x => x.event_id));
    const matchingTasks = new Set(snap.events.filter(e => sourceEvents.has(e.id)).map(e => e.task_id));
    assert.ok(matchingTasks.size, "selected batch requires a sourced trigger");
    const tasks = page.locator("#tree .tree-row.affected[data-task]");
    await tasks.first().waitFor();
    const taskId = await tasks.first().getAttribute("data-task");
    assert.ok(matchingTasks.has(taskId), "highlight corresponds to source and task in ledger");
    if (snap.permissions?.includes("reruns")) {
      const open = page.locator("#record-pane").getByRole("button", {name:"要求重新判断",exact:true});
      await open.click();
      assert.ok(await page.locator("#action-form").isVisible(), "review action dialog");
      await page.locator("#cancel").click();
      assert.ok(!(await page.locator("#action-form").isVisible()), "review dialog cancellation");
    }
    await tasks.first().locator(".tree-title").click();
    const dialog = page.locator("#task-dialog");
    assert.equal(await dialog.isVisible(), false, "tree selection keeps the three panes in view");
    const openTask = page.locator("#node-detail").getByRole("button", {name:"查看任务详情",exact:true});
    await openTask.click();
    await dialog.waitFor();
    assert.equal(await dialog.getAttribute("data-task"), taskId, "selected task detail");
    await page.keyboard.press("Escape");
    assert.equal(await dialog.isVisible(), false);
    assert.equal(await sameSelection(page), anchor, "closing task preserves the message cursor");
    await openTask.click();

    stage = "task source to message";
    const source = dialog.locator("button[data-message]").first();
    const target = await source.getAttribute("data-message");
    await source.click();
    assert.equal(await dialog.isVisible(), false, "jump back from task");
    assert.equal(await sameSelection(page), target, "source jump selects the same original record");
    assert.equal(await page.locator("#mode-batch").getAttribute("aria-pressed"), "true", "source jump preserves its processing batch");

    stage = "mobile navigation";
    await mobileLayout(page);
    await page.setViewportSize({width:1440,height:900});
    await desktopLayout(page);
    assert.deepEqual(faults, [], "browser errors");
    console.log(JSON.stringify({result:"passed",columns:widths,mobileWidth:390,liveNavigation:true}));
    await context.close();
  } finally {
    await browser.close();
  }
}

main().catch(() => {
  // Avoid printing potentially private message text from locator diagnostics.
  console.error("Browser acceptance failed at " + stage);
  process.exitCode = 1;
});
