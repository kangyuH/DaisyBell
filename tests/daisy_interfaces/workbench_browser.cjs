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

const panes = ["tree", "chat"];
const headings = ["任务树", "消息列表"];
let stage = "configuration";

async function desktopLayout(page) {
  const boxes = await Promise.all(panes.map((pane) => page.locator("#" + pane + "-pane").boundingBox()));
  assert.ok(boxes.every((box) => box && box.width > 160 && box.height > 300), "pane dimensions");
  assert.equal(await page.locator(".layout > .pane").count(), panes.length, "two workbench panes");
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

async function mobileLayout(page) {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.locator('#chat-pane').waitFor({state:"visible"});
  for (const active of ["chat", "tree", "chat"]) {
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
    await page.locator('[data-act="tools"]').click();
    await page.locator('[data-act="review"]').click();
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
    stage = "desktop two columns";
    const widths = await desktopLayout(page);
    assert.equal(await page.locator("#tree-time").inputValue(), "latest");
    assert.equal(await checkedMessage(page), snap.batches.at(-1).anchor, "start at the last batch");
    assert.ok(await page.locator("#next").isDisabled());

    stage = "message and batch navigation";
    await page.locator("#mode-message").click();
    await page.locator("#start").click();
    assert.equal(await page.locator("#scrub").inputValue(), "0", "initial replay position");
    assert.equal(await page.locator("#prev").isDisabled(), true, "initial boundary");
    assert.equal(await checkedMessage(page), null, "initial state has no selected message");
    await page.locator("#end").click();
    assert.equal(await page.locator("#next").isDisabled(), true, "last boundary");
    const old = await checkedMessage(page);
    const step = Number(await page.locator("#scrub").inputValue()) > 1 ? "#prev" : "#next";
    await page.locator(step).click();
    const moved = await checkedMessage(page);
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
    assert.equal(await checkedMessage(page), pre.message_id);
    const message = page.locator("#message-dialog");
    const selectedBubble = page.locator('#messages [aria-current="true"]');
    assert.equal(await message.isVisible(), false, "replay navigation keeps the workspace in view");
    await selectedBubble.click();
    const messageSize = await message.boundingBox();
    assert.ok(messageSize.width > 720 && messageSize.height > 680, "larger message dialog");
    assert.deepEqual(await message.getByRole("tab").allTextContents(), ["关联任务", "批次消息", "运行情况"]);
    const taskPanel = message.locator("#message-task");
    await taskPanel.getByRole("heading", {name:"截至本步尚待判断"}).waitFor();
    await taskPanel.getByRole("button", {name:"查看后续处置批"}).click();
    assert.equal(await page.locator("#mode-batch").getAttribute("aria-pressed"), "true");
    const batch = snap.batches.find(b => b.id === pre.batch_id);
    const trigger = snap.messages.find(m => m.id === batch.anchor);
    assert.equal(await checkedMessage(page), pre.message_id, "jump to batch keeps member selected");
    assert.ok((await page.locator("#position").textContent()).endsWith("#" + trigger.seq), "batch timeline is at its trigger");

    stage = "batch members and run";
    await message.getByRole("tab", { name: "批次消息" }).click();
    const members = snap.members.filter(m => m.batch_id === batch.id).sort((a, b) => a.position - b.position);
    const entries = message.locator("#batch-messages [data-message]");
    const memberIds = await entries.evaluateAll(elements => elements.map(e => e.dataset.message));
    assert.deepEqual(memberIds, members.map(m => m.message_id), "complete batch membership in processing order");
    for (const [index, member] of members.entries()) {
      const original = snap.messages.find(m => m.id === member.message_id);
      if (original?.text)
        assert.ok((await entries.nth(index).textContent()).includes(original.text), "full message body");
    }
    await message.getByRole("tab", { name: "运行情况" }).click();
    const runs = message.locator("#batch-runs");
    await runs.getByRole("combobox", { name: "选择处理记录" }).waitFor();
    await runs.getByRole("heading", { name: "Daemon 运行尝试" }).waitFor();
    if (snap.permissions?.includes("reruns")) {
      await runs.getByRole("button", {name:"要求重新判断",exact:true}).click();
      assert.ok(await page.locator("#action-form").isVisible(), "review action dialog");
      await page.locator("#cancel").click();
      assert.ok(!(await page.locator("#action-form").isVisible()), "review dialog cancellation");
    }

    stage = "message to task";
    await message.getByRole("tab", { name: "关联任务" }).click();
    const sourceEvents = new Set(snap.sources.filter(x => x.message_id === pre.message_id).map(x => x.event_id));
    const matchingTasks = new Set(snap.events.filter(e => sourceEvents.has(e.id)).map(e => e.task_id));
    const tasks = page.locator("#tree .tree-row.affected[data-task]");
    const taskId = await tasks.first().getAttribute("data-task");
    assert.ok(matchingTasks.has(taskId), "highlight corresponds to source and task in ledger");
    await page.keyboard.press("Escape");
    await tasks.first().locator(".tree-title").click();
    const dialog = page.locator("#task-dialog");
    await dialog.waitFor();
    const taskSize = await dialog.boundingBox();
    assert.ok(taskSize.width > 720 && taskSize.height > 680, "larger task dialog");
    assert.equal(await dialog.getAttribute("data-task"), taskId, "tree opens selected task");
    assert.deepEqual(await dialog.getByRole("tab").allTextContents(), ["完整事件线", "会话列表"]);
    assert.ok(await dialog.locator("#task-content").isVisible());
    await dialog.getByRole("tab", { name: "会话列表" }).click();
    assert.ok(await dialog.locator("#task-sessions").isVisible());
    await page.keyboard.press("Escape");
    assert.equal(await checkedMessage(page), pre.message_id, "closing task preserves the message cursor");
    await tasks.first().locator(".tree-title").click();

    stage = "task source to message";
    const source = dialog.locator("#task-content .message-jump").first();
    const target = await source.getAttribute("data-message");
    await source.click();
    await message.waitFor();
    assert.equal(await dialog.isVisible(), false, "source jump opens the message");
    assert.equal(await checkedMessage(page), target, "source jump selects the same original record");
    if (snap.members.some(member => member.message_id === target))
      assert.equal(await page.locator("#mode-batch").getAttribute("aria-pressed"), "true", "source jump selects its processing batch");
    await page.keyboard.press("Escape");

    stage = "mobile navigation";
    await mobileLayout(page);
    await selectedBubble.click();
    await message.getByRole("tab", { name: "运行情况" }).click();
    const mobileBounds = await message.boundingBox();
    assert.ok(mobileBounds && mobileBounds.x >= 0 && mobileBounds.x + mobileBounds.width <= 391, "dialog fits the mobile viewport");
    await message.locator("#close-message").click();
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
