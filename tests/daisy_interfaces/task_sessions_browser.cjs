// Start via python3 -m acceptance.task_sessions. Local fixture, no account or agent required.
"use strict";
const { chromium } = require("playwright");
const assert = require("node:assert/strict");

async function main() {
  const origin = process.argv[2];
  assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/);
  const browser = await chromium.launch();
  const p = await browser.newPage({ viewport: { width: 1440, height: 860 } });
  const faults = [];
  p.setDefaultTimeout(4500);
  p.on("pageerror", (e) => faults.push(String(e)));
  p.on("response", (r) => {
    if (r.status() >= 400) faults.push([r.url(), r.status()]);
  });
  await p.route("**/*", (route) =>
    route
      .request()
      .url()
      .startsWith(origin + "/")
      ? route.continue()
      : route.abort(),
  );
  const act = (name, root = "") =>
    p
      .locator(root + " [data-sc='" + name + "']:visible")
      .first()
      .click();
  const field = (k, root = ".sc-chat") => p.locator(root + " [data-field='" + k + "']");
  const capture = async (name) => {
    if (process.env.DAISY_UI_SHOTS) await p.screenshot({ path: process.env.DAISY_UI_SHOTS + "/" + name + ".png" });
  };
  const start = async (device) => {
    await act("new");
    if (device) await field("device", ".sc-panel").selectOption(device);
    await act("create");
    await field("prompt").waitFor();
  };
  const send = async (prompt) => {
    await field("prompt").fill(prompt);
    await act("send");
  };
  const ready = () => p.locator(".sc-chat .sc-answer").last().waitFor();
  try {
    await p.goto(origin);
    await p.fill("#token", "operator");
    await p.click("#signin button");
    await p.locator("[data-act='pick:T-12']").first().click();
    await p.click("[data-act='tab:sessions']");
    await act("devices");
    await field("root0", ".sc-panel").selectOption({ index: 1 });
    const root = await field("root0", ".sc-panel").inputValue();
    const saved = p.waitForResponse((r) => r.url().endsWith("/sessions/root"));
    await act("root:0");
    await saved;
    await p.locator(".sc-panel [data-sc='preferred:1']").waitFor();
    await act("preferred:1");
    await p.locator(".sc-panel [data-sc='preferred:0']").waitFor();
    await act("dismiss");
    await act("new");
    assert.equal(await field("device", ".sc-panel").inputValue(), "lab");
    await field("device", ".sc-panel").selectOption("desk");
    assert.ok((await p.locator("#sc-preview").innerText()).includes(root));
    await field("preferred", ".sc-panel").check();
    await act("create");
    await field("upload").setInputFiles({
      name: "notes.txt",
      mimeType: "text/plain",
      buffer: Buffer.from("fixture"),
    });
    await send("检查 <b>开放日</b> & 闭馆时间");
    await ready();
    await p.locator("[data-sc^='handoff:']").first().click();
    await field("summary", ".sc-panel").fill("03 区先核对开放日");
    await p.locator("[data-sc^='confirm-summary:']").click();
    await p.locator(".sc-panel").waitFor({ state: "hidden" });
    await act("files", ".sc-chat");
    await act("mention:0");
    assert.match(await field("prompt").inputValue(), /^@\/workspace\/.*notes.txt/);
    await field("prompt").fill("Preserve this draft");
    await p.evaluate(() => refresh());
    assert.equal(await field("prompt").inputValue(), "Preserve this draft");
    await field("prompt").fill("");
    await capture("chat");
    await act("close");
    await start("lab");
    await act("summaries", ".sc-chat");
    assert.match(await p.locator(".sc-panel").innerText(), /03 区先核对开放日/);
    await act("dismiss");
    await act("files", ".sc-chat");
    await p.locator(".sc-panel[open]").getByText("暂无文件").waitFor();
    await act("dismiss");
    await field("model").selectOption("model-b");
    assert.equal(await field("effort").inputValue(), "medium");
    await send("wait");
    await p.locator(".sc-live").waitFor();
    await act("close");
    await act("open:0");
    await p.locator(".sc-live").waitFor();
    await act("access", ".sc-chat");
    await act("confirm-access");
    await p.locator(".sc-chat [aria-checked='false']").waitFor();
    await p.getByText("已中断", { exact: true }).waitFor();
    await act("close");
    await capture("list");
    await act("spaces");
    await capture("spaces");
    await act("choose:0");
    assert.equal(await p.locator("#task-console [data-sc=access]").getAttribute("aria-checked"), "true");
    // A second conversation shares the lock, never the first one's streamed answer.
    await act("open:1");
    await send("wait");
    await p.locator(".sc-live").waitFor();
    const owner = await p.locator("#task-console [data-sc='open:1']").first().innerText();
    assert.match(owner, /执行中/);
    await act("close");
    await start("desk");
    await field("prompt").fill("独立草稿");
    await p.getByText("此工作区有其他会话正在执行", { exact: true }).waitFor();
    assert.equal(await p.locator(".sc-chat [data-sc='send']").isDisabled(), true);
    assert.doesNotMatch(await field("feed").innerText(), /处理中/);
    const post = async (op, fields) => {
      const response = await p.request.post(origin + "/api/projects/paper/sessions/" + op, {
        headers: { Authorization: "Bearer operator" },
        data: { task_id: "T-12", ...fields },
      });
      assert.ok(response.ok());
      return response.json();
    };
    const running = (await post("catalog", {})).sessions.find((s) => s.running);
    await post("interrupt", { turn_id: running.running });
    await p.locator(".sc-chat [data-sc='send']:enabled").waitFor();
    assert.equal(await field("prompt").inputValue(), "独立草稿");
    assert.doesNotMatch(await field("feed").innerText(), /已中断/);
    await act("close");
    await act("open:2");
    await p.locator(".sc-answer").first().waitFor();
    assert.equal(await p.locator(".sc-answer b").count(), 0);
    assert.match(await field("usage").innerText(), /26%/);
    for (const width of [320, 390, 760, 960, 1320]) {
      await p.setViewportSize({ width, height: 740 });
      assert.ok(
        await p.locator(".sc-chat").evaluate((node) => node.scrollWidth <= node.clientWidth + 1),
        "chat overflow " + width,
      );
      if (width === 390) await capture("mobile");
    }
    await act("close");
    await p.setViewportSize({ width: 320, height: 740 });
    await p.evaluate(() => (document.documentElement.dataset.theme = "dark"));
    await act("new");
    assert.equal(await field("device", ".sc-panel").inputValue(), "desk");
    assert.ok(await p.locator(".sc-panel").evaluate((node) => node.scrollWidth <= node.clientWidth + 1));
    await capture("narrow");
    await act("dismiss");
    await p.setViewportSize({ width: 1440, height: 860 });
    await capture("dark");
    assert.deepEqual(faults, []);
    console.log("workbench session flow, task handoff, attachment, isolation, reconnect, interrupt and widths OK");
  } catch (error) {
    console.error(
      faults,
      await p
        .locator("body")
        .innerText()
        .then((t) => t.slice(-720)),
    );
    console.error(
      await p.locator("#outline button").evaluateAll((xs) => xs.slice(0, 6).map((x) => x.dataset.act)),
    );
    await capture("error");
    throw error;
  } finally {
    await browser.close();
  }
}

main().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
