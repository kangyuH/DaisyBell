"use strict";

// Run from the checkout with Node + Playwright and python3. This test starts its
// own loopback Core on a fresh synthetic ledger and never targets an existing URL.
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const { once } = require("node:events");
const { chromium } = require("playwright");

const fixture = `
import sys, threading, tempfile
from daisy_v2.server import server
from tests.daisy_service.test_core import config
with tempfile.TemporaryDirectory() as root:
    cfg = config(root)
    cfg["lease_seconds"] = 90
    cfg["tokens"]["operator-for-test"] = {
        "role": "human", "projects": ["example"], "permissions": ["read", "dispatcher"]
    }
    with server(cfg) as http:
        threading.Thread(target=http.serve_forever, daemon=True).start()
        print(http.server_port, flush=True)
        sys.stdin.read()
        http.shutdown()
`;

async function check(page, origin) {
  const errors = [];
  page.on("pageerror", err => errors.push(err.message));
  page.setDefaultTimeout(6000);
  async function post(path, role, data) {
    const response = await page.request.post(origin + path, {
      headers: { Authorization: "Bearer " + role + "-for-test" }, data
    });
    assert.ok(response.ok());
    return response.json();
  }
  async function call(name, args) {
    const params = { name, arguments: { project: "example", ...args } };
    const { result } = await post("/mcp", "daemon", { jsonrpc: "2.0", id: 1, method: "tools/call", params });
    assert.equal(result.isError, false);
    return result.structuredContent;
  }
  const entries = ["primary", "review"];
  const { run_id } = await post("/api/events", "ingress", {
    identity: "bot-a", chat_id: "room-a", message_id: "trigger", mentions: ["bot-a"], text: "Example"
  });
  await page.goto(origin);
  await page.locator("#token").fill("operator-for-test");
  await page.locator("#signin button").click();
  await page.locator('[data-act="tools"]').click();
  await page.locator('[data-act="review"]').click();
  await page.locator("#debug-toggle").click();
  await page.locator("#debug-confirm").click();
  const select = page.locator("#dispatcher-runtime");
  await select.waitFor();
  assert.ok(await select.isDisabled());
  assert.match(await page.locator("#entry-state").innerText(), /暂不可选/);
  await call("queue_list", { entries });
  await page.locator("#sync").click();
  await select.locator('option[value="review"]').waitFor({ state: "attached" });
  assert.deepEqual(await select.locator("option").allTextContents(), ["跟随本机默认", ...entries]);
  await select.selectOption("review");
  await page.getByText("已保存入口，下次领取生效。").waitFor();
  const args = { run_id, owner: "worker", product: "primary", entries };
  const claim = await call("queue_claim", args);
  assert.equal(claim.runtime, "review");
  await call("queue_list", { entries: ["primary"] });
  await page.locator("#sync").click();
  await page.locator("#entry-state").waitFor();
  assert.equal(await select.inputValue(), "review");
  assert.ok(await select.locator('option[value="review"]').isDisabled());
  await page.setViewportSize({ width: 390, height: 844 });
  await select.selectOption("");
  await page.getByText("下次领取将使用本机默认入口。").waitFor();
  assert.equal(await select.inputValue(), "");
  await call("queue_release", { run_id, lease_token: claim.lease_token });
  assert.equal((await call("queue_claim", args)).runtime, "primary");
  await page.locator("#sync").click();
  await select.locator('option[value="review"]:enabled').waitFor({ state: "attached" });
  await page.locator("#messages [data-message]").first().click();
  await page.getByRole("tab", { name: "运行情况" }).click();
  const history = page.locator("#batch-runs");
  await history.getByText(/选定入口 primary/).waitFor();
  assert.match(await history.innerText(), /选定入口 review/);
  assert.match(await history.innerText(), /启动上报\s+未登记/);
  assert.deepEqual(errors, []);
}

async function main() {
  const browser = await chromium.launch({ channel: process.env.DAISY_BROWSER_CHANNEL });
  const core = spawn("python3", ["-B", "-c", fixture], { stdio: ["pipe", "pipe", "inherit"] });
  try {
    const [port] = await Promise.race([
      once(core.stdout, "data"),
      once(core, "exit").then(() => { throw new Error("Core fixture exited before startup"); }),
    ]);
    await check(await browser.newPage(), "http://127.0.0.1:" + Number(port));
    console.log("Dispatcher entries passed on Chromium " + browser.version());
  } finally {
    core.stdin.end();
    await browser.close();
  }
}
main().catch(err => { console.error(err); process.exitCode = 1; });
