// A deterministic OpenAI-compatible stream for the native Pi SDK acceptance test.
// Only the model endpoint is replaced. Every MCP request goes to the real HTTP server.
import { randomUUID } from "node:crypto";
import fs from "node:fs";
import path from "node:path";

const { decision, gateway, maxTokens = 4096 } = JSON.parse(fs.readFileSync(process.argv[6], "utf8"));
const provider = "synthetic";
const modelName = "test-stream";
const endpoint = gateway ? "https://gateway.example.org/v1" : "https://models.example.org/v1";
const credential = gateway ? "synthetic-gateway-key" : "synthetic-test-value";
const realFetch = globalThis.fetch;

export default function configure(sdk) {
  const authStorage = sdk.AuthStorage.inMemory();
  const modelRegistry = new sdk.ModelRegistry(authStorage, path.resolve("models.json"));
  const headers = gateway ? { "User-Agent": "TestClient/1.0", "x-test-session": randomUUID() } : undefined;
  modelRegistry.registerProvider(provider, {
    apiKey: credential, api: "openai-completions", baseUrl: endpoint, headers,
    models: [{
      id: modelName, name: modelName, reasoning: false, input: ["text"], contextWindow: 65536, maxTokens,
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
      compat: { supportsDeveloperRole: false, supportsStore: false, maxTokensField: "max_tokens" }
    }]
  });
  return {
    authStorage, modelRegistry, model: modelRegistry.find(provider, modelName), thinkingLevel: "off",
    settingsManager: sdk.SettingsManager.inMemory({ retry: { enabled: false }, compaction: { enabled: false } })
  };
}

let sessionHeader, sessionToken;
globalThis.fetch = async (input, init) => {
  const url = typeof input === "string" ? input : input.url ?? String(input);
  if (url.startsWith("http://127.0.0.1:") && url.endsWith("/mcp")) {
    sessionToken = new Headers(init.headers).get("authorization")?.replace(/^Bearer /, "");
    return realFetch(input,init);
  }
  if (url !== endpoint + "/chat/completions") throw Error("unexpected provider URL");
  const headers = new Headers(init.headers);
  const headerID = headers.get("x-test-session");
  if (gateway) {
    if (headers.get("authorization") !== "Bearer synthetic-gateway-key" ||
        headers.get("user-agent") !== "TestClient/1.0" ||
        !/^[0-9a-f-]{36}$/.test(headerID ?? "") || (sessionHeader && headerID !== sessionHeader)) {
      throw Error("incorrect gateway credentials or headers");
    }
    sessionHeader = headerID;
  } else if (headerID || headers.get("authorization") !== "Bearer synthetic-test-value") {
    throw Error("incorrect direct credentials or headers");
  }
  const request = JSON.parse(init.body);
  if (request.model !== modelName || request.max_tokens !== maxTokens || "max_completion_tokens" in request) {
    throw Error("incorrect model or output limit");
  }
  const allowed = new Set(["project_context", "batch_context", "run_context", "task_tree", "task_detail",
    "message_context", "topic_history", "get_message_tasks", "apply_decision", "dispatch_result"]);
  if (request.tools.some(t => !allowed.has(t.function.name))) throw Error("unexpected native tool");
  if (!sessionToken || init.body.includes(sessionToken) || init.body.includes(credential)) {
    throw Error("leaked or missing credentials");
  }
  const user = request.messages.filter(m=>m.role === "user").map(m=>JSON.stringify(m)).join(" ");
  if (!user.includes("dispatcher") || !user.includes("synthetic")) throw Error("role or synthetic context missing");
  const run = user.match(/run_[a-f0-9]{32}/)?.[0];
  const batch = user.match(/batch_[a-f0-9]{32}/)?.[0];
  if (!run || !batch) throw Error("missing frozen identifiers");
  const project = "synthetic";
  const sequence = [
    ["run_context",{project,run_id:run}],
    ["project_context",{project}],
    ["task_tree",{project}],
    ["batch_context",{project,batch_id:batch}],
    ["apply_decision",{project,run_id:run,key:run,...decision}]
  ];
  const count = request.messages.filter(m=>m.role === "tool").length;
  const tool = sequence[count];
  const id = "synthetic_" + count;
  const pieces = [];
  function chunk(delta, finish_reason = null) {
    const data = {id,object:"chat.completion.chunk",created:1,model:request.model,
      choices:[{index:0,delta,finish_reason}]};
    if (finish_reason) {
      const tokens = Math.min(request.max_tokens, 3);
      data.usage = {prompt_tokens: 17, completion_tokens: tokens, total_tokens: 17 + tokens};
    }
    pieces.push("data: "+JSON.stringify(data)+"\n\n");
  }
  if (request.max_tokens === 1) {
    chunk({role:"assistant",content:"."});
    chunk({},"length");
  } else if (tool) {
    if (!request.tools.some(t=>t.function.name===tool[0])) throw Error("fixture expected native MCP tool");
    chunk({role:"assistant",tool_calls:[{index:0,id:"call_"+count,type:"function",function:{name:tool[0],arguments:JSON.stringify(tool[1])}}]});
    chunk({},"tool_calls");
  } else {
    chunk({role:"assistant",content:"已取得本次业务回执。"});
    chunk({},"stop");
  }
  pieces.push("data: [DONE]\n\n");
  return new Response(pieces.join(""),{status:200,headers:{"Content-Type":"text/event-stream"}});
};
