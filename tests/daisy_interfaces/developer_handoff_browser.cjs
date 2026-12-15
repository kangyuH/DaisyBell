"use strict";

// Inspect the live acceptance.developer_handoff fixture after the agent handoff.
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const { chromium } = require("playwright");

async function run(base, tokenFile, expectedUpdate) {
  if (!base || !tokenFile || !["127.0.0.1", "localhost", "[::1]"].includes(new URL(base).hostname))
    throw new Error("Usage: developer_handoff_browser.cjs <loopback-url> <fixture-human-token-file> [expected-live-update]");
  const browser = await chromium.launch({ channel: process.env.DAISY_BROWSER_CHANNEL || "chrome" });
  try {
    const page = await browser.newPage({ viewport: { width: 1500, height: 950 } });
    const errors = [];
    page.on("pageerror", err => errors.push(err.message));
    await page.goto(base);
    await page.locator("#token").fill((await fs.readFile(tokenFile, "utf8")).trim());
    await page.locator("#signin button").click();
    await page.locator('[data-act="tools"]').click();
    await page.locator('[data-act="review"]').click();
    await page.locator("#tree-time").selectOption("latest");
    async function detail(title) {
      await page.locator("#tree").getByRole("button", { name: title, exact: true }).click();
      return page.locator("#task-dialog #task-content");
    }
    const parent = await detail("Monthly report");
    await parent.getByText("tests/month-boundary", { exact: true }).waitFor();
    const dialog = page.locator("#task-dialog");
    await dialog.getByRole("tab", { name: "会话列表" }).click();
    assert.match(await dialog.locator("#task-sessions").innerText(), /codex/i);
    await page.keyboard.press("Escape");
    const child = await detail("Check month boundary");
    await child.getByText("Month boundary verified", { exact: false }).first().waitFor();
    const detailText = await child.innerText();
    for (const term of ["Monthly report", "任务目标", "验收条件"])
      assert.ok(detailText.toLowerCase().includes(term.toLowerCase()), "missing " + term);
    await dialog.getByRole("tab", { name: "会话列表" }).click();
    const sessions = await dialog.locator("#task-sessions").innerText();
    assert.match(sessions, /cursor/i);
    assert.match(sessions, /workstation-b/i);
    await dialog.getByRole("tab", { name: "完整事件线" }).click();
    if (expectedUpdate) {
      assert.equal(await page.locator("#dispatcher-controls").isVisible(), false);
      assert.equal(await child.getByText(expectedUpdate, { exact: true }).count(), 0);
      console.log("Waiting for an external event in the open, read-only task view.");
      await child.getByText(expectedUpdate, { exact: true }).waitFor({ timeout: 35000 });
    }
    assert.deepEqual(errors, []);
    console.log("Browser verified parent, child, goal, acceptance, native sources, attribution and evidence.");
  } finally {
    await browser.close();
  }
}
run(...process.argv.slice(2)).catch(err => { console.error(err); process.exitCode = 1; });
