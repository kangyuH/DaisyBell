"use strict";

// Run from the repository root. Private Git, HTTP and browser live only for this test.
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const { createInterface } = require("node:readline");
const { chromium } = require("playwright");

async function run() {
  const browser = await chromium.launch({channel: process.env.DAISY_BROWSER_CHANNEL});
  const core = spawn("python3", ["-B", "-u", "-m", "acceptance.wiki_preview", "--browser"], { stdio: ["pipe", "pipe", "inherit"] });
  const lines = createInterface({input: core.stdout})[Symbol.asyncIterator]();
  const response = async cmd => {
    if (cmd) core.stdin.write(cmd + "\n");
    const message = await lines.next();
    assert(!message.done, "Preview stopped unexpectedly");
    const result = JSON.parse(message.value);
    assert(!result.error, result.error);
    return result;
  };
  const errors = [];
  const page = await browser.newPage({viewport: {width: 1360, height: 860}});
  page.setDefaultTimeout(6000);
  page.on("pageerror", err => { errors.push(err.message); console.error(err.message); });
  const failures = [];
  let discard = true;
  page.on("response", response => {
    if (response.status() >= 400) failures.push([response.status(), new URL(response.url()).pathname]);
  });
  page.on("dialog", d => discard ? d.accept() : d.dismiss());
  const click = sel => page.locator(sel).click();
  const wiki = page.frameLocator("#project-wiki iframe");
  const get = sel => wiki.locator(sel);
  const press = sel => get(sel).click();
  const shot = async name => {
    if (process.env.DAISY_WIKI_SCREEN)
      await page.screenshot({ path: process.env.DAISY_WIKI_SCREEN + name + ".png" });
  };
  const text = async (sel, phrase) => get(sel).filter({hasText:phrase}).first().waitFor();
  const enter = async (url, token) => {
    await page.waitForLoadState("networkidle");
    await page.goto("about:blank");
    await page.goto(url);
    await page.fill("#token", token);
    await click("#signin button");
    await page.locator("#daily").waitFor();
  };
  const proof = async (version, title) => {
    await text("#title", title);
    await text("#versions", "V" + version);
    assert(page.url().endsWith("#wiki/p/atlas/" + version + "/proof"));
    await get("#body img[src]").waitFor();
    const swatch = await get("#body img").evaluate(async img => {
      await img.decode();
      const canvas = document.createElement("canvas");
      const ctx = canvas.getContext("2d");
      ctx.drawImage(img, 0, 0);
      return Array.from(ctx.getImageData(25, 25, 1, 1).data);
    });
    assert.deepEqual(swatch, version === 1 ? [171,62,39,255] : [31,91,155,255]);
  };
  const layout = async () => {
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    assert(await get("body").evaluate(b => b.scrollWidth <= b.clientWidth));
    assert(await get("#mast").evaluate(b => b.scrollWidth <= b.clientWidth));
  };
  try {
    const {port, image, access} = await response();
    const url = "http://127.0.0.1:" + port + "/";
    await enter(url, access.operator);
    const openProof = async () => {
      await click('[data-act="view:wiki"]');
      await text("#title", "图册");
      await press('#body [data-page="proof"]');
    };
    await openProof();
    await proof(1, "页码");
    const oldUrl = page.url();
    await layout();
    await shot("old");
    await press("#find");
    await get("#query").fill("校对");
    await text("#results", "2 个结果");
    await press("#results [data-go=proof]");
    await press("#edit");
    await get("#new-title").fill("逐页复核");
    discard = false;
    await click('[data-act="project"]');
    await click('[data-act="choose:empty"]');
    assert.equal(await page.locator("#project").inputValue(), "p");
    assert.equal(await get("#new-title").inputValue(), "逐页复核");
    // Opening the review console hides the frame but keeps its unsaved form.
    await click('[data-act="tools"]');
    await click('[data-act="review"]');
    await page.locator("#workspace").waitFor();
    await page.locator("#project").selectOption("empty");
    assert.equal(await page.locator("#project").inputValue(), "p", "cancel switch from review");
    await click("#exit");
    assert(await page.locator("#workspace").isVisible(), "cancel exit from review");
    await click("#back-reader");
    assert.equal(await get("#new-title").inputValue(), "逐页复核");
    discard = true;
    await get("#aliases").fill("校对, 页码");
    await get("#markdown").fill("先检查封面，再逐页核对。\n\n");
    await get("#image").setInputFiles({name: "blue.png", mimeType: "image/png", buffer:Buffer.from(image,"base64")});
    await get("#markdown").evaluate(el => new Promise(resolve => {
      const check = () => el.value.includes("assets/") ? resolve() : requestAnimationFrame(check);
      check();
    }));
    await get("#note").fill("说明先后次序，替换示意图");
    await press("#edit-form .primary");
    await text("#title", "逐页复核");
    await text("#versions", "草稿 V2");
    await press("#past");
    await press('#sheet-content [data-do="0"]');
    await text("#sheet-content", "先检查封面");
    await press("#cancel");
    await get("#body p").first().evaluate(p => {
      const range = document.createRange();
      range.selectNodeContents(p);
      const selection = getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
    });
    await press("#annotate");
    await get("#remark").fill("确认封面范围");
    await press("#sheet-content form .primary");
    await text("#panel", "确认封面范围");
    await press("[data-resolve]");
    await text("#panel", "已解决");
    await press("#dismiss");
    await press("#check");
    await get("#scope").fill("面向首次校对人员，说明图册交付");
    await get("#evidence").fill("交付规则第 2 条，先核封面，再逐页核对。");
    await press('button[value="submit"]');
    await text("#sheet-content", "等待全文审阅");
    assert.equal((await response("review")).stage, "DECIDE");
    await press('#sheet-content [data-do="refresh"]');
    await press('button[value="agree"]');
    await get("#eligibility").selectOption("eligible");
    await press('button[value="approve"]');
    await text("#sheet-content", "已确认 · 可供项目采用");
    await get("#release-note").fill("图册复核规则");
    await press('button[value="publish"]');
    await text("#selection", "采用 V1 · 已发布 V2");
    await press("#versions");
    await press('#sheet-content [data-do="adopt"]');
    await text("#selection", "采用 V2 · 已发布 V2");
    assert.deepEqual(await response("selected"), {version:2, generation:2});
    await click('[data-act="view:tasks"]');
    await page.locator("#board").waitFor();
    await openProof();
    await proof(2, "逐页复核");
    const newUrl = page.url();
    await press("#versions");
    await press('#sheet-content [data-do="1"]');
    await text("#title","页码");
    await press("#versions");
    await press('#sheet-content [data-do="compare"]');
    await text("#sheet-content","先检查封面");
    await press("#cancel");
    await press("#versions");
    await press('#sheet-content [data-do="adopt"]');
    await text("#selection", "采用 V1 · 已发布 V2");
    assert.deepEqual(await response("selected"), {version:1, generation:3});
    await click('[data-act="view:tasks"]');
    await openProof();
    await proof(1, "页码");
    await enter(newUrl, access.operator);
    await proof(2, "逐页复核");
    await text("#selection", "采用 V1 · 已发布 V2");
    await page.setViewportSize({width:390,height:844});
    await layout();
    await shot("mobile");
    await page.setViewportSize({width:1360,height:860});
    await click('[data-act="project"]');
    await click('[data-act="choose:empty"]');
    await press("#first");
    await get("#new-title").fill("空白首页");
    await get("#markdown").fill("这是另一个项目。");
    await get("#note").fill("创建首页");
    await press("#edit-form .primary");
    await text("#title","空白首页");
    assert(!await get("body").evaluate(b => b.textContent.includes("逐页复核")));
    await click('[data-act="project"]');
    await click('[data-act="choose:other"]');
    await page.locator("#board").waitFor();
    assert.equal(await page.locator("#project-wiki iframe").count(),0);
    assert.equal(await page.locator('[data-act="view:wiki"]').count(),0);
    await enter(oldUrl, access.reader);
    await text("#title", "页码");
    assert(!await get("#edit").isVisible());
    await press("#crumbs [data-go=book]");
    await text("#title", "图册");
    await page.goBack();
    await text("#title", "页码");
    assert.equal(page.url(), oldUrl);
    await enter(url + "#wiki/p/atlas/8/proof", access.reader);
    await text("#opening","未找到");
    assert(!await get("#shell").isVisible());
    assert.deepEqual(failures, [[404, "/api/projects/p/wiki/overview"]]);
    await enter(url + "#wiki/p/atlas/invalid/proof", access.reader);
    await page.locator("#board").waitFor();
    assert.equal(await page.locator("#project-wiki iframe").count(),0);
    await enter(oldUrl, access["project-only"]);
    assert.equal(await page.locator("#project-wiki iframe").count(),0);
    assert.equal(await page.locator('[data-act="view:wiki"]').count(),0);
    assert.deepEqual(errors,[]);
    console.log("Workspace reading, editing, discussion, approval, publication, adoption and rollback passed on Chromium " + browser.version());
  } catch (error) {
    await shot("error");
    if (await page.locator("#project-wiki iframe").count())
      console.error("Wiki state", await get("body").innerText({timeout:1000}).catch(() => "unavailable"));
    throw error;
  } finally {
    await page.waitForLoadState("networkidle").catch(() => {});
    await browser.close();
    if (core.exitCode === null && !core.signalCode) {
      const stopped = new Promise(resolve => core.once("exit", resolve));
      core.stdin.end("quit\n");
      assert.equal(await stopped, 0);
    } else assert.equal(core.exitCode, 0);
  }
}
run().catch(err => { console.error(err); process.exitCode = 1; });
