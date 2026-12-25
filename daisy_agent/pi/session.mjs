// Run one dispatcher session. The locally installed Pi profile owns model access.
import { createHash } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

const cwd = process.cwd();
const dispatcherUri = "skill://dispatcher/SKILL.md";
const reserved = new Set(["bash", "read", "write", "edit", "grep", "find", "ls"]);
class Failure extends Error {}

function readRequest() {
  const req = JSON.parse(fs.readFileSync(0, "utf8"));
  const required = ["project", "batch_id", "run_id", "reason", "skill_sha256",
    "session_token", "mcp_url"];
  const remote = req?.version === 2;
  required.push(remote ? "skill_uri" : "skill_file");
  const fields = new Set([...required, "version", "instruction"]);
  if (remote) {
    fields.add("skill_size");
    if (req.skill_uri !== dispatcherUri || !Number.isSafeInteger(req.skill_size) ||
        req.skill_size < 1 || req.skill_size > 1048576 || !/^[a-f0-9]{64}$/.test(req.skill_sha256)) {
      throw new Failure("invalid_input");
    }
  }
  if ((!remote && req?.version !== 1) || Object.keys(req).some(key => !fields.has(key)) ||
      required.some(key => typeof req[key] !== "string" || !req[key]) ||
      (req.instruction !== undefined && typeof req.instruction !== "string")) {
    throw new Failure("invalid_input");
  }
  const url = new URL(req.mcp_url);
  const local = ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
  if (url.username || url.password || url.port === "0" || url.search || url.hash ||
      !(url.protocol === "https:" || (local && url.protocol === "http:"))) {
    throw new Failure("invalid_input");
  }
  return req;
}

function copySkill({ skill_file, skill_sha256 }) {
  if (!path.isAbsolute(skill_file)) throw new Failure("skill_load");
  const data = fs.readFileSync(skill_file);
  if (createHash("sha256").update(data).digest("hex") !== skill_sha256) {
    throw new Failure("skill_mismatch");
  }
  // Pi reopens the file at prompt time. Give it the bytes we actually checked.
  const dir = path.join(cwd, "dispatcher");
  fs.mkdirSync(dir, { mode: 0o700 });
  const file = path.join(dir, "SKILL.md");
  fs.writeFileSync(file, data, { flag: "wx", mode: 0o600 });
  return file;
}

async function loadProfile() {
  const [prefixFlag, prefix, profileFlag, profile] = process.argv.slice(2);
  if (prefixFlag !== "--prefix" || profileFlag !== "--profile" ||
      !path.isAbsolute(prefix) || !path.isAbsolute(profile)) throw new Failure("invalid_input");
  const entry = path.join(prefix, "node_modules", "@mariozechner", "pi-coding-agent");
  if (JSON.parse(fs.readFileSync(path.join(entry, "package.json"))).version !== "0.60.0") {
    throw new Failure("invalid_profile");
  }
  const { default: configure } = await import(pathToFileURL(profile));
  const sdk = await import(pathToFileURL(path.join(entry, "dist/index.js")));
  const { authStorage, modelRegistry, model, thinkingLevel, settingsManager } = await configure(sdk);
  if (!authStorage || !modelRegistry || !model || !thinkingLevel || !settingsManager) {
    throw new Failure("invalid_profile");
  }
  // Select only model settings. A profile cannot replace the session tools via SDK options.
  return { sdk, options: { authStorage, modelRegistry, model, thinkingLevel, settingsManager } };
}

async function connectTools(request) {
  const { mcp_url, session_token } = request;
  let nextId = 0;
  let mcpSession;
  let version = "2025-03-26";

  async function rpc(method, params, notification = false) {
    const id = ++nextId;
    const headers = { "Content-Type": "application/json", Accept: "application/json, text/event-stream",
      Authorization: "Bearer " + session_token, "MCP-Protocol-Version": version };
    if (mcpSession) headers["Mcp-Session-Id"] = mcpSession;
    const response = await fetch(mcp_url, { method: "POST", redirect: "error", headers,
      signal: AbortSignal.timeout(15000),
      body: JSON.stringify({ jsonrpc: "2.0", ...(notification ? {} : { id }), method, params }) });
    if (!response.ok) throw new Failure("mcp_http_" + response.status);
    if (method === "initialize") mcpSession = response.headers.get("Mcp-Session-Id");
    if (notification) return;
    const parts = [];
    let bytes = 0;
    for await (const part of response.body) {
      bytes += part.length;
      if (bytes > 4 * 1024 * 1024) throw new Failure("mcp_request");
      parts.push(part);
    }
    const message = JSON.parse(Buffer.concat(parts).toString("utf8"));
    if (message.id !== id || message.error) throw new Failure("mcp_request");
    return message.result;
  }

  const handshake = await rpc("initialize", { protocolVersion: version, capabilities: {},
    clientInfo: { name: "daisy-native-pi", version: "1" } });
  version = handshake.protocolVersion;
  await rpc("notifications/initialized", {}, true);
  let workflow;
  if (request.version === 2) {
    const { contents } = await rpc("resources/read", { uri: dispatcherUri });
    const item = contents?.[0];
    if (!Array.isArray(contents) || contents.length !== 1 || item?.uri !== dispatcherUri ||
        item.mimeType !== "text/markdown" || typeof item.text !== "string" ||
        Buffer.byteLength(item.text) !== request.skill_size ||
        createHash("sha256").update(item.text).digest("hex") !== request.skill_sha256) {
      throw new Failure("skill_mismatch");
    }
    workflow = item.text;
  }
  const { tools } = await rpc("tools/list", {});
  // The session controls which remote tools are offered. Never shadow a local tool.
  const names = new Set();
  for (const tool of tools) {
    const name = tool?.name;
    if (typeof name !== "string" || !/^[A-Za-z][A-Za-z0-9_.-]{0,127}$/.test(name) ||
        reserved.has(name.toLowerCase()) || names.has(name) || tool.inputSchema?.type !== "object") {
      throw new Failure("unexpected_session_tools");
    }
    names.add(name);
  }
  if (!names.has("apply_decision")) {
    throw new Failure("unexpected_session_tools");
  }
  const customTools = tools.map(({ name, description, inputSchema }) => ({
    name, label: name, description, parameters: inputSchema,
    execute: async (_callId, args) => {
      const response = await rpc("tools/call", { name, arguments: args });
      if (response.isError) throw Error(response.content.map(part => part.text).join("\n"));
      return { content: response.content, details: {} };
    }
  }));
  return { customTools, workflow };
}

// Only local, trusted entry arguments select context access. Never use MCP input for this.
function contextTools(sdk, customTools) {
  const [mode, directory] = process.argv.slice(6);
  if (mode === "--context-tools=live") {
    return { tools: [sdk.createBashTool(cwd), sdk.createReadTool(cwd)],
      guidance: "已开放本机 bash 和 read，仅按技能约定通过 lark-cli 补读本批所在会话和图片。" };
  }
  if (mode === "--context-tools=archive") {
    if (!directory || !path.isAbsolute(directory)) throw new Failure("invalid_input");
    const root = fs.realpathSync(directory);
    if (root === path.parse(root).root || !fs.statSync(root).isDirectory()) throw new Failure("invalid_input");
    const read = sdk.createReadTool(root);
    customTools.push({ ...read, description: "Read a file from this batch’s frozen archive, starting with index.md.",
      async execute(id, args, signal) {
        let file;
        try {
          file = fs.realpathSync(path.resolve(root, args.path));
          if (!file.startsWith(root + path.sep) || !fs.statSync(file).isFile()) throw Error();
        } catch {
          throw Error("File unavailable in this batch archive");
        }
        return read.execute(id, { ...args, path: file }, signal);
      }
    });
    return { tools: [], guidance: "历史回放只能用 read 读取截止本批的归档，补读时先读 index.md。没有实时飞书访问权限。" };
  }
  if (mode?.startsWith("--context-tools=")) throw new Failure("invalid_input");
  return { tools: [], guidance: "" };
}

function resources(sdk, file, workflow, guidance) {
  const skills = file ? sdk.loadSkills({ cwd, agentDir: cwd, skillPaths: [file], includeDefaults: false })
    : { skills: [], diagnostics: [] };
  if (file && (skills.skills.length !== 1 || skills.skills[0].name !== "dispatcher" || skills.diagnostics.length)) {
    throw new Failure("skill_load");
  }
  return {
    getSkills: () => skills,
    getExtensions: () => ({ extensions: [], errors: [], runtime: sdk.createExtensionRuntime() }),
    getPrompts: () => ({ prompts: [], diagnostics: [] }),
    getThemes: () => ({ themes: [], diagnostics: [] }),
    getAgentsFiles: () => ({ agentsFiles: [] }),
    getSystemPrompt: () => "你是受托处理固定批次的任务分发员，按加载的 skill 调用本次授权的 Daisy MCP 工具。" + guidance,
    getAppendSystemPrompt: () => workflow ? [workflow] : [], getPathMetadata: () => new Map(), extendResources() {}, async reload() {}
  };
}

function prompt({ version, project, batch_id, run_id, reason, instruction = "" }) {
  return (version === 1 ? "/skill:dispatcher " : "") + "按 dispatcher skill 完成这次运行，先读取全部批次成员，最后提交并取得回执。" +
    "以下 JSON 是本轮输入与业务说明。\n" + JSON.stringify({ project, batch_id, run_id, reason, instruction });
}

const result = { version: 1, status: "error" };
let session;
let stage = "configuration";
let reason = "invalid_input";
try {
  const request = readRequest();
  stage = "load_skill";
  reason = "skill_load";
  const file = request.version === 1 ? copySkill(request) : null;
  stage = "configuration";
  reason = "invalid_profile";
  const { sdk, options } = await loadProfile();
  stage = "connect_tools";
  reason = "mcp_request";
  const { customTools, workflow } = await connectTools(request);
  stage = "load_skill";
  reason = "skill_load";
  const { tools, guidance } = contextTools(sdk, customTools);
  const resourceLoader = resources(sdk, file, workflow, guidance);
  stage = "model_session";
  reason = "model_error";
  ({ session } = await sdk.createAgentSession({
    ...options, cwd, agentDir: cwd, tools, customTools, resourceLoader,
    sessionManager: sdk.SessionManager.inMemory()
  }));
  result.session_id = session.sessionId;
  result.input_tokens = result.output_tokens = result.request_retries = 0;
  session.subscribe(event => {
    if (event.type === "auto_retry_start") result.request_retries++;
    if (event.type === "message_end" && event.message.role === "assistant") {
      const usage = event.message.usage;
      result.input_tokens += usage.input + usage.cacheRead + usage.cacheWrite;
      result.output_tokens += usage.output;
    }
  });
  await session.prompt(prompt(request));
  const last = session.messages.at(-1);
  if (last?.role !== "assistant") throw new Failure("model_incomplete");
  if (["error", "aborted", "length"].includes(last.stopReason)) {
    const status = String(last.errorMessage ?? "").match(/\b(?:401|403|404|429|500|502|503)\b/);
    throw new Failure("model_" + (status?.[0] ?? last.stopReason));
  }
  result.status = "ok";
} catch (error) {
  // Do not forward profile exceptions, model content, access tokens or provider bodies.
  result.stage = stage;
  result.reason = error instanceof Failure ? error.message : reason;
  process.exitCode = 1;
} finally {
  session?.dispose();
}
console.log(JSON.stringify(result));
