const ginno = "http://127.0.0.1:8787";
const compactionOpening = "You are a context summarization agent.";

function isCompactionPrompt(content) {
  return (Array.isArray(content) ? content : [content]).some(part => {
    const text = typeof part === "string" ? part : part?.text;
    return typeof text === "string" && text.startsWith(compactionOpening);
  });
}

function isCompactionRequest(body) {
  const matches = message => ["system", "developer"].includes(message?.role) &&
    isCompactionPrompt(message.content);
  return isCompactionPrompt(body.system) || isCompactionPrompt(body.instructions) ||
    (Array.isArray(body.messages) && body.messages.some(matches)) ||
    (Array.isArray(body.input) && body.input.some(matches));
}

export async function onRequest(body, ctx) {
  if (ctx.agent !== "ginno" || !["local", "magpie-key"].includes(ctx.origin) ||
      !/^[a-f0-9]{32}$/.test(ctx.session) || body.client_metadata !== undefined) return;
  // A thread_source would take priority over Magpie's compaction detection.
  if (isCompactionRequest(body)) return;
  const response = await fetch(ginno + "/api/sessions/" + ctx.session, {signal: ctx.signal, redirect: "error"});
  if (!response.ok) return;
  const meta = await response.json();
  if (meta.id === ctx.session && meta.type === "subagent") {
    return {...body, client_metadata: {thread_source: "collab_spawn", ginno_label_test: "1"}};
  }
}
