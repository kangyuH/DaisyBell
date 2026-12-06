// The SDK owns the model and tool loop. This adapter only supplies scoped remote tools.
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

const request = JSON.parse(fs.readFileSync(0, "utf8"));
const { url, token, skillFile, prompt, prefix, model } = request;
let nextId = 0;
let mcpSession;
let version = "2025-03-26";
let session;
let stage = "configuration";

async function rpc(method, params, notification = false) {
  const id = ++nextId;
  const headers = {"Content-Type":"application/json", Accept:"application/json, text/event-stream",
    Authorization:"Bearer " + token, "MCP-Protocol-Version":version};
  if (mcpSession) headers["Mcp-Session-Id"] = mcpSession;
  const response = await fetch(url, {method:"POST", redirect:"error", headers,
    signal:AbortSignal.timeout(15000),
    body:JSON.stringify({jsonrpc:"2.0", ...(notification ? {} : {id}), method, params})});
  if (!response.ok) throw new Error("MCP HTTP " + response.status);
  if (method === "initialize") mcpSession = response.headers.get("Mcp-Session-Id");
  if (notification) return;
  const message = await response.json();
  if (message.id !== id || message.error) throw new Error("MCP request failed");
  return message.result;
}

try {
  if (!process.env.DEEPSEEK_API_KEY) throw Error("missing_model_key");
  const entry = path.join(prefix, "node_modules", "@mariozechner", "pi-coding-agent");
  if (JSON.parse(fs.readFileSync(path.join(entry, "package.json"))).version !== "0.60.0") {
    throw Error("unexpected_pi_version");
  }
  const sdk = await import(pathToFileURL(path.join(entry, "dist/index.js")));
  stage = "connect_tools";
  const handshake = await rpc("initialize", {protocolVersion:version, capabilities:{}, clientInfo:{name:"daisy-native-pi",version:"1"}});
  version = handshake.protocolVersion;
  await rpc("notifications/initialized", {}, true);
  const {tools} = await rpc("tools/list", {});
  const allowed = new Set(["project_context","batch_context","run_context","task_tree","task_detail",
    "message_context","topic_history","get_message_tasks","apply_decision","dispatch_result"]);
  if (!tools.some(tool => tool.name === "apply_decision") || tools.some(tool => !allowed.has(tool.name))) {
    throw Error("unexpected_session_tools");
  }
  const nativeTools = tools.map(({name,description,inputSchema}) => ({
    name, label:name, description, parameters:inputSchema,
    execute:async (_callId,args) => {
      const response = await rpc("tools/call", {name,arguments:args});
      if (response.isError) throw Error(response.content.map(part=>part.text).join("\n"));
      return {content:response.content,details:{}};
    }
  }));
  stage = "load_skill";
  const home = process.cwd();
  const skills = sdk.loadSkills({cwd:home,agentDir:home,skillPaths:[skillFile],includeDefaults:false});
  if (skills.skills.length !== 1 || skills.diagnostics.length) throw Error("skill_load");
  const resources = {
    getSkills:()=>skills,getExtensions:()=>({extensions:[],errors:[],runtime:sdk.createExtensionRuntime()}),
    getPrompts:()=>({prompts:[],diagnostics:[]}),getThemes:()=>({themes:[],diagnostics:[]}),
    getAgentsFiles:()=>({agentsFiles:[]}),getSystemPrompt:()=>"你是受托处理固定批次的任务分发员，按加载的 skill 调用本次授权的 Daisy MCP 工具。",
    getAppendSystemPrompt:()=>[], getPathMetadata:()=>new Map(), extendResources(){}, async reload(){}
  };
  const auth = sdk.AuthStorage.inMemory();
  const models = new sdk.ModelRegistry(auth,path.join(home,"models.json"));
  models.registerProvider("deepseek",{apiKey:"DEEPSEEK_API_KEY",api:"openai-completions",baseUrl:"https://api.deepseek.com",
    models:[{id:model,name:model,reasoning:false,input:["text"],contextWindow:65536,maxTokens:8192,
      cost:{input:0,output:0,cacheRead:0,cacheWrite:0},
      compat:{supportsDeveloperRole:false,supportsStore:false,maxTokensField:"max_tokens"}}]});
  session = (await sdk.createAgentSession({cwd:home,agentDir:home,authStorage:auth,
    modelRegistry:models,model:models.find("deepseek",model),thinkingLevel:"off",tools:[],
    customTools:nativeTools,resourceLoader:resources,sessionManager:sdk.SessionManager.inMemory(),
    settingsManager:sdk.SettingsManager.inMemory({retry:{enabled:false},compaction:{enabled:false}})})).session;
  stage = "model_session";
  await session.prompt("/skill:" + skills.skills[0].name + " " + prompt);
  const last = session.messages.at(-1);
  if (last?.role !== "assistant" || ["error","aborted","length"].includes(last.stopReason)) {
    const numeric = String(last?.errorMessage ?? "").match(/\b(?:401|403|404|429|500|502|503)\b/);
    throw Error("model_" + (numeric?.[0] ?? last?.stopReason ?? "incomplete"));
  }
  console.log(JSON.stringify({product:"pi",session_id:session.sessionId}));
} catch (error) {
  // Never persist model content, access tokens or provider error bodies here.
  const classification = String(error.message).match(/^(?:model_(?:\d{3}|error|aborted|length|incomplete)|missing_model_key|unexpected_pi_version|unexpected_session_tools|skill_load|MCP HTTP \d{3})$/)?.[0];
  console.error(JSON.stringify({stage,reason:classification ?? "failed"}));
  process.exitCode=1;
} finally {
  session?.dispose();
}
