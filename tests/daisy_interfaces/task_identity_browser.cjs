"use strict";

// Exercise the deployed private directory contract with synthetic, scope-local fixtures.
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");
const { chromium } = require("playwright");

const taskId = "task_0123456789abcdef0123456789abcdef";
const skill = "skill://daisy-developer/SKILL.md";
const specialProject = "demo /#%";
const specialTask = "T?1! 例";
const assets = path.resolve(__dirname, "../../daisy_ui");
const doc = { "/": ["index.html", "text/html"], "/ui/app.css": ["app.css", "text/css"], "/ui/app.js": ["app.js", "text/javascript"] };

function snapshot(project) {
  const id = project === specialProject ? specialTask : taskId;
  const task = { id, project, title: "验收任务", version: 1, status: "open" };
  const senders = [["app-a", "room-1", "ou_test"], ["app-a", "room-1", "cli_test"],
    ["app-a", "room-1", "unknown"], ["app-a", "room-2", "ou_test"], ["app-b", "room-1", "ou_test"]];
  const messages = senders.map(([identity, chat_id, sender], i) => ({
    id: "m" + i, identity, chat_id, sender, text: "消息 " + i, topic_id: "thread", seq: i + 1,
    received: i + 2, platform_ts: i + 2, mentions: i === 0 ? ["cli_test", "unmapped"] : [],
  }));
  return { permissions: ["read"], messages, tasks: [task], task_history: [{ ...task, task_id: id, created: 1, event_id: "seed" }] };
}

async function main() {
  const browser = await chromium.launch({ channel: process.env.DAISY_BROWSER_CHANNEL });
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(8000);
    await page.addInitScript(() => {
      Object.defineProperty(navigator, "clipboard", { value: {
        async writeText(text) {
          if (window.denyClipboard) throw Error("Synthetic permission denial");
          window.copiedCommand = text;
        },
      } });
    });
    let namesRequests = 0, releaseOldRequest, signalOldRequest;
    const oldPending = new Promise(resolve => { signalOldRequest = resolve; });
    const errors = [];
    page.on("pageerror", err => errors.push(err.message));
    await page.route("https://fixture.test/**", async route => {
      const request = route.request(), pathname = new URL(request.url()).pathname;
      assert.equal(request.method(), "GET");
      if (doc[pathname]) {
        const [asset, contentType] = doc[pathname];
        return route.fulfill({ contentType, body: await fs.readFile(path.join(assets, asset)) });
      }
      assert.equal(request.headers().authorization, "Bearer fixture");
      if (pathname === "/api/projects") return route.fulfill({ json: { projects: [{ id: "one" }, { id: "two" }, { id: specialProject }] } });
      const [, , , project, resource] = pathname.split("/");
      if (resource === "snapshot") return route.fulfill({ json: snapshot(decodeURIComponent(project)) });
      if (resource === "dispatcher") return route.fulfill({ json: { revision: 1, can_write: false } });
      assert.equal(resource, "display-names");
      if (project !== "one") return route.fulfill({ status: 403, json: {} });
      if (++namesRequests === 2) {
        signalOldRequest();
        await new Promise(resolve => { releaseOldRequest = resolve; });
      }
      return route.fulfill({ json: { entries: [
        { identity: "app-a", chat_id: "room-1", id: "ou_test", name: "测试成员一" },
        { identity: "app-a", chat_id: "room-1", id: "cli_test", name: "测试机器人" },
        { identity: "app-a", chat_id: "room-2", id: "ou_test", name: "测试成员二" },
        { identity: "app-b", chat_id: "room-1", id: "ou_test", name: "测试成员三" },
      ] } });
    });
    await page.goto("https://fixture.test/");
    assert.equal(namesRequests, 0);
    await page.locator("#token").fill("fixture");
    await page.locator("#signin button").click();
    await page.locator('[data-act="tools"]').click();
    await page.locator('[data-act="review"]').click();
    const bubble = id => page.locator('#messages [data-message="' + id + '"] b');
    const current = page.locator('#messages [aria-current="true"]');
    await current.waitFor();
    assert.equal(await current.getAttribute("data-message"), "m4", "no batch defaults to the last message");
    assert.equal(await page.locator("#tree-time").inputValue(), "latest");
    await page.locator("#thread").selectOption({ index: 0 });
    await bubble("m0").getByText("测试成员一", { exact: true }).waitFor();
    assert.equal(await bubble("m1").textContent(), "测试机器人");
    assert.equal(await bubble("m2").textContent(), "unknown");
    await page.locator('#messages [data-message="m0"]').click();
    const message = page.locator("#message-dialog");
    await message.locator("summary").filter({ hasText: "原文与消息标识" }).click();
    assert.match(await message.innerText(), /@测试机器人、@unmapped/);
    for (const panel of ["batch-messages", "batch-runs"]) {
      await message.locator('[aria-controls="' + panel + '"]').click();
      const empty = message.locator("#" + panel);
      assert.ok(await empty.isVisible());
      assert.ok((await empty.innerText()).trim(), "unbatched message has an empty-state explanation");
    }
    await page.keyboard.press("Escape");
    await page.locator("#thread").selectOption({ index: 1 });
    assert.equal(await bubble("m3").textContent(), "测试成员二");
    await page.locator("#thread").selectOption({ index: 2 });
    assert.equal(await bubble("m4").textContent(), "测试成员三");

    await page.locator("#tree-time").selectOption("latest");
    const title = page.locator("#tree .tree-title");
    assert.equal(await title.locator("code").textContent(), taskId);
    await title.click();
    const task = page.locator("#task-dialog");
    await task.getByRole("heading", { name: "验收任务" }).waitFor();
    assert.equal(await page.evaluate(() => window.copiedCommand), undefined, "opening a task preserves the clipboard");
    assert.equal(await title.getAttribute("aria-pressed"), "true");
    await task.getByRole("tab", { name: "完整事件线" }).press("ArrowRight");
    const sessions = task.getByRole("tabpanel", { name: "会话列表" });
    assert.ok(await sessions.isVisible());
    assert.match(await sessions.innerText(), /暂无关联会话/);
    await task.locator("#copy-task").click();
    const command = await page.evaluate(() => window.copiedCommand);
    assert.match(command, /已连接的 Daisy MCP/);
    assert.ok(command.includes(skill));
    assert.ok(command.includes("只读"));
    assert.ok(command.endsWith("daisy://projects/one/tasks/" + taskId));
    assert.ok(!command.includes("验收任务") && !command.includes("fixture"));
    await page.evaluate(() => { window.denyClipboard = true; });
    await task.locator("#copy-task").click();
    const manual = task.getByRole("textbox");
    await manual.waitFor();
    assert.equal(await manual.inputValue(), command);
    assert.equal(await manual.evaluate(n => n.selectionEnd - n.selectionStart), command.length);
    await page.keyboard.press("Escape");

    await page.locator("#tree-time").selectOption("history");
    await page.locator("#prev").click();
    await page.locator("#sync").click();
    await oldPending;
    assert.equal(await current.getAttribute("data-message"), "m3", "refresh keeps the replay cursor");
    assert.equal(await page.locator("#tree-time").inputValue(), "history");
    await page.locator("#project").selectOption("two");
    await current.waitFor();
    assert.equal(await current.getAttribute("data-message"), "m4");
    assert.equal(await page.locator("#tree-time").inputValue(), "latest");
    await page.locator("#thread").selectOption({ index: 0 });
    await bubble("m0").getByText("ou_test", { exact: true }).waitFor();
    const oldResponse = page.waitForResponse(r => r.url().endsWith("/one/display-names"));
    releaseOldRequest();
    await (await oldResponse).finished();
    assert.equal(await bubble("m0").textContent(), "ou_test");
    assert.equal(await page.locator("#manual-task-command").count(), 0);
    // A different project and reserved characters must round-trip through the task URI.
    await page.locator("#project").selectOption(specialProject);
    await title.getByText(specialTask, { exact: true }).waitFor();
    await title.click();
    await page.evaluate(() => { window.denyClipboard = false; });
    await task.locator("#copy-task").click();
    const encoded = "daisy://projects/demo%20%2F%23%25/tasks/T%3F1%21%20%E4%BE%8B";
    assert.ok((await page.evaluate(() => window.copiedCommand)).endsWith(encoded));
    await page.keyboard.press("Escape");
    await page.locator("#exit").click();
    assert.equal(await page.locator("[data-person]").count(), 0);
    assert.deepEqual(errors, []);
    console.log("Task copy and scoped display names passed on Chromium " + browser.version());
  } finally { await browser.close(); }
}
main().catch(err => { console.error(err); process.exitCode = 1; });
