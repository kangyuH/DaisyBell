"use strict";

// Offline reader acceptance. All data and API responses are synthetic.
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");
const { chromium } = require("playwright");

const taskId = 'child:"<tag>';
const sample = "📎已核对，周五更新清单。";
function fixture() {
  const tasks = [
    { id: "root", title: "月度报告" },
    { id: "group", title: "收集月末数据", parent_id: "root" },
    {
      id: taskId,
      title: "确认清单 <img src=x>",
      parent_id: "group",
      goal: "核对条目",
      acceptance: "数据一致",
      agent_sources: [
        { actor: "Reader", source_agent: "sample", session_id: "test-session", created: 7 },
      ],
    },
    { id: "other", title: "发布报告", parent_id: "root" },
  ];
  const messages = Array.from({ length: 125 }, (_, i) => ({
    identity: "app",
    chat_id: "room",
    topic_id: "one",
    id: "m:" + i,
    sender: "sender",
    platform_ts: 1728000000 + i,
    received: 1728000000 + i,
    text: "记录 " + i,
    seq: i + 1,
  }));
  Object.assign(messages[0], { text: sample, topic_id: null, platform_id: "one" });
  messages[1].text = "<script>alert(1)</script>";
  messages[121].topic_id = "two";
  messages[122].identity = "second";
  messages[123].chat_id = "other";
  messages[124].chat_id = "other";
  return {
    permissions: ["read"],
    tasks,
    messages,
    display_names: [{ identity: "app", chat_id: "room", id: "sender", name: "样例成员" }],
    task_history: tasks.map((t) => ({ ...t, task_id: t.id, event_id: "seed", created: 1 })),
    events: [
      { id: "init", task_id: "group", origin: "dispatch", kind: "initialize", created: 2, seq: 0,
        actor: "dispatcher", child_task_id: taskId, body: "由首个子任务触发初始化。" },
      { id: "old", task_id: "other", origin: "dispatch", created: 3, seq: 1 },
      { id: "current", task_id: taskId, origin: "dispatch", created: 4, seq: 2, supersedes: "old" },
      {
        id: "work",
        task_id: taskId,
        origin: "work",
        actor: "Reader",
        body: "补充说明",
        created: 6,
        seq: 3,
        evidence: [{ kind: "test", ref: "sample/report" }],
      },
    ],
    sources: [
      { event_id: "old", message_id: "m:0" },
      { event_id: "current", message_id: "m:0" },
    ],
    fragments: [
      {
        group_id: "g",
        message_id: "m:0",
        event_id: "current",
        mode: "rewrite",
        start: 0,
        end: sample.length - 1,
        original_start: 1,
        original_end: 4,
        text: "已确认",
      },
    ],
  };
}

async function main() {
  const browser = await chromium.launch({ channel: process.env.DAISY_BROWSER_CHANNEL });
  try {
    const page = await browser.newPage({ viewport: { width: 1366, height: 850 } });
    page.setDefaultTimeout(5000);
    const data = fixture(),
      errors = [];
    page.on("pageerror", (e) => {
      errors.push(e.message);
      console.error(e.message);
    });
    await page.route("**/*", async (route) => {
      const req = route.request(),
        u = new URL(req.url());
      assert.equal(req.method(), "GET");
      assert.equal(u.origin, "https://fixture.test");
      const assets = {
        "/": ["index.html", "text/html"],
        "/ui/app.css": ["app.css", "text/css"],
        "/ui/app.js": ["app.js", "text/javascript"],
      };
      if (assets[u.pathname]) {
        const [file, contentType] = assets[u.pathname];
        return route.fulfill({
          contentType,
          body: await fs.readFile(path.resolve(__dirname, "../../daisy_ui", file)),
        });
      }
      assert.equal(req.headers().authorization, "Bearer fixture");
      if (u.pathname === "/api/projects")
        return route.fulfill({
          json: { projects: [{ id: "first", title: "项目示例" }, { id: "empty" }] },
        });
      if (u.pathname.endsWith("/dispatcher"))
        return route.fulfill({ json: { revision: 1, can_write: false } });
      assert.ok(u.pathname.endsWith("/snapshot"));
      return route.fulfill({
        json: u.pathname.includes("/first/") ? data : { permissions: [], tasks: [], messages: [] },
      });
    });
    const $ = (selector) => page.locator(selector);
    const action = (name) => $("[data-act=" + JSON.stringify(name) + "]").first();
    const click = (name) => action(name).click();
    const fits = async () =>
      assert.ok(
        await page.evaluate(() =>
          [
            document.documentElement,
            ...document.querySelectorAll("#daily .scroller,#reader,#mast"),
          ].every((e) => e.scrollWidth <= e.clientWidth + 1),
        ),
      );
    await page.goto("https://fixture.test/");
    await $("#token").fill("fixture");
    await $("#signin button").click();
    await $("#outline").waitFor();
    assert.equal(await $("#workspace").isVisible(), false);
    assert.equal(await $("#reader img").count(), 0);
    assert.match(await $("#reader").innerText(), /已确认/);
    assert.match(await $("#reader").innerText(), /sample\/report/);
    await fits();
    await click("fold-all");
    assert.equal(await $("#outline .leaf").count(), 0);
    await click("fold-all");
    await click("pick:group");
    assert.match(await $("#paper").innerText(), /父任务初始化/);
    assert.doesNotMatch(await $("#paper").innerText(), /未找到原文/);
    assert.equal(await $('#paper [data-act^="source:"]').count(), 0);
    await $("#paper").getByText("查看触发初始化的子任务").click();
    assert.match(await $("#paper").innerText(), /已确认/);
    await click("tab:info");
    assert.match(await $("#paper").innerText(), /数据一致/);
    assert.match(await $("#paper").innerText(), /child%3A%22%3Ctag%3E/);
    assert.equal(await $("#reader-notes button").count(), 0);
    await click("tab:sessions");
    assert.match(await $("#paper").innerText(), /test-session/);
    await click("tab:events");
    await $('#paper [data-act^="source:"]').click();
    assert.equal(await $("#paper mark").textContent(), "已核对");
    await $('#paper .source-actions [data-act^="locate:"]').click();
    assert.equal(await $("#feed .located .entry-text").textContent(), sample);
    assert.equal(await $("#feed .located .related").count(), 1);
    assert.equal(await $("#feed .located strong").textContent(), "样例成员");
    assert.equal(await $("#feed script").count(), 0);
    assert.equal(await $("#sourceList .room").count(), 3);
    assert.equal(await $("#feed .post").count(), 100);
    // A jump to the oldest original opens a bounded window around it.
    await click("newer");
    assert.equal(await $("#feed .post").count(), 121);
    await fits();

    // Reordering rooms and topics must not move an open thread.
    const room = await $("#sourceList .chosen").getAttribute("title");
    const heading = await $("#topicPicker option:checked").textContent();
    Object.assign(data.messages[120], { topic_id: "three", platform_ts: 1800000001 });
    data.messages[122].platform_ts = 1800000002;
    await click("tools");
    await click("sync");
    await $("#toast").getByText("已刷新").waitFor();
    assert.equal(await $("#sourceList .chosen").getAttribute("title"), room);
    assert.equal(
      (await $("#topicPicker option:checked").textContent()).split("　")[0],
      heading.split("　")[0],
    );
    assert.equal(await $("#feed .post").count(), 120);
    await $("#feed .located .related").click();
    assert.match(await $("#reader h2").textContent(), /确认清单/);
    assert.ok(await $("#paper .source").isVisible());
    await $('#paper .source-actions [data-act^="review:"]').click();
    await $("#message-dialog").waitFor();
    await page.keyboard.press("Escape");
    await $("#back-reader").click();
    assert.ok(await $("#paper .source").isVisible());
    await page.keyboard.press("Control+k");
    await $("#query").fill("记录 122");
    await $("#query").press("Enter");
    assert.equal(await $("#feed .located strong").textContent(), "sender");
    assert.equal(await $("#feed .post").count(), 1);
    await page.setViewportSize({ width: 375, height: 780 });
    await $("#roomPicker").selectOption("0");
    await fits();
    await click("view:tasks");
    await fits();
    await $("#reader .back").click();
    await click("pick:" + taskId);
    await fits();
    await click("project");
    await click("choose:empty");
    await $("#outline .blank").waitFor();
    assert.doesNotMatch(await $("#daily").textContent(), /样例成员|已核对|确认清单/);
    await click("view:messages");
    assert.match(await $("#inbox").innerText(), /暂无消息/);
    await click("tools");
    await click("exit");
    await $("#login").waitFor();
    assert.equal(await $("#daily").innerText().then((text) => text.trim()), "");
    assert.deepEqual(errors, []);
    console.log("Task and message reader verified.");
  } finally {
    await browser.close();
  }
}
main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
