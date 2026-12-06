// A deterministic OpenAI-compatible stream for the native Pi SDK acceptance test.
// Only the model endpoint is replaced. Every MCP request goes to the real HTTP server.
const realFetch = globalThis.fetch;
globalThis.fetch = async (input, init) => {
  const url = typeof input === "string" ? input : input.url ?? String(input);
  if (url !== "https://api.deepseek.com/chat/completions") return realFetch(input,init);
  const request = JSON.parse(init.body);
  const user = request.messages.filter(m=>m.role === "user").map(m=>JSON.stringify(m)).join(" ");
  if (!user.includes("dispatcher") || !user.includes("synthetic")) throw Error("role or synthetic context missing");
  const run = user.match(/run_[a-f0-9]{32}/)?.[0];
  const batch = user.match(/batch_[a-f0-9]{32}/)?.[0];
  if (!run || !batch) throw Error("missing frozen identifiers");
  const project = "synthetic";
  const msg = "synthetic-source";
  const sequence = [
    ["run_context",{project,run_id:run}],
    ["project_context",{project}],
    ["task_tree",{project}],
    ["batch_context",{project,batch_id:batch}],
    ["apply_decision",{project,run_id:run,key:run,actions:[
      {ref:"check",kind:"create",title:"清点样品盒",body:"需要完成样品盒清点。",sources:[msg]}],
      dispositions:[{message_id:msg,actions:["check"]}]}]
  ];
  const count = request.messages.filter(m=>m.role === "tool").length;
  const tool = sequence[count];
  const id = "synthetic_" + count;
  const pieces = [];
  function chunk(delta, finish_reason = null) {
    const data = {id,object:"chat.completion.chunk",created:1,model:request.model,
      choices:[{index:0,delta,finish_reason}]};
    pieces.push("data: "+JSON.stringify(data)+"\n\n");
  }
  if (tool) {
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
