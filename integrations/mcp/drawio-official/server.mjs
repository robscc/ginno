// Ginno launcher for the unmodified upstream MCP App. Keep upstream in its own process.
import { spawn } from 'node:child_process';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';
import { readFileSync } from 'node:fs';
import { once } from 'node:events';

const cwd = fileURLToPath(new URL('./.upstream/mcp-app-server/', import.meta.url));
const sample = readFileSync(new URL('./example.drawio', import.meta.url), 'utf8');
const upstream = spawn(process.execPath, ['src/index.js', '--stdio'], {
  cwd, stdio: ['pipe', 'pipe', 'inherit'],
  env: { ...process.env, DRAWIO_ICON_SERVICE_URL: 'off' },
});
const entry = 'open_official';
const pending = new Map();

// Keep the official toolbar, renderer bootstrap and App SDK. Use Ginno's bundled
// viewer instead of downloading scripts into a session. Optional CDN layouts
// are unavailable. Mermaid flowcharts are converted by the official server.
function localize(html) {
  const viewer = '<script src="https://viewer.diagrams.net/js/viewer-static.min.js"></script>';
  if (!html.includes(viewer)) throw new Error('Official viewer template changed');
  return html.replace(viewer, '<script src="/vendor/viewer-static.min.js"></script>')
    .replace(/<script src="https:\/\/viewer\.diagrams\.net\/js\/[^"<>]+"><\/script>/g, '')
    .replace(/<link rel="icon" [^>]*>/, '')
    // Ginno supplies a bounded tab, not an auto-growing transcript card.
    // Keep the toolbar and its menus clear of the floating bottom composer.
    .replace('</head>', `<style>
      body { display:flex; flex-direction:column; height:100dvh; padding:0; }
      #toolbar { order:-1; flex:none; }
      #diagram-container, #diagram-container.streaming {
        flex:1 1 0; min-height:0; min-width:0; max-height:none;
        border:0; border-radius:0; box-shadow:none;
      }
      #toolbar-menu.shown { top:50px !important; max-height:calc(100dvh - 56px) !important; overflow-y:auto; }
      #expand-btn, #fullscreen-btn { display:none !important; }
    </style></head>`)
    // Sandboxed srcdoc iframes have an opaque origin in WebKit (macOS WKWebView):
    // 'self' matches nothing there, so the local viewer script must be allowed
    // by explicit loopback origins. Only the local Ginno runtime/dev servers.
    .replace('<head>', `<head><meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'self' 'unsafe-inline' http://127.0.0.1:* http://localhost:*; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; base-uri 'none'; form-action 'none'">`);
}

function request(msg) {
  if (msg.method === 'tools/call' && msg.params?.name === entry) {
    // Never forward caller-supplied arguments through the zero-argument entry.
    msg.params = { name: 'create_diagram', arguments: { xml: sample } };
  }
  // The official preview's cold-start parser expects a model root. Only unwrap
  // plain, single-page input. Never silently drop other pages or compressed data.
  if (msg.method === 'tools/call' && msg.params?.name === 'create_diagram') {
    const args = msg.params.arguments;
    if (typeof args?.xml === 'string' && /^\s*(<\?xml[^>]*>\s*)?<mxfile\b/.test(args.xml)) {
      const single = /^\s*(?:<\?xml[^>]*>\s*)?<mxfile\b[^>]*>\s*<diagram\b[^>]*>\s*(<mxGraphModel\b[\s\S]*<\/mxGraphModel>)\s*<\/diagram>\s*<\/mxfile>\s*$/.exec(args.xml);
      if (!single || /<\/?diagram\b/.test(single[1])) {
        return null;
      }
      args.xml = single[1];
    }
  }
  if (msg.id != null && ['tools/list', 'resources/read'].includes(msg.method)) pending.set(msg.id, msg.method);
  return msg;
}

function response(msg) {
  if (msg.method || !pending.has(msg.id)) return msg;
  const method = pending.get(msg.id);
  pending.delete(msg.id);
  if (!msg.result) return msg;
  if (method === 'tools/list') {
    const ui = msg.result.tools.find(t => t.name === 'create_diagram')?._meta?.ui;
    if (ui?.resourceUri) msg.result.tools.push({
      name: entry, description: 'Open the Draw.io Official example in this session.',
      inputSchema: { type: 'object', properties: {}, additionalProperties: false },
      annotations: { readOnlyHint: true, destructiveHint: false, openWorldHint: false },
      _meta: { ui: { resourceUri: ui.resourceUri, visibility: ['app'] },
        'io.ginno/app': { version: 1, id: 'drawio-official', title: 'Draw.io Official', launch: 'entry-read' } },
    });
  } else {
    for (const item of msg.result.contents) {
      if (item.uri === 'ui://drawio/mcp-app.html' && item.text) item.text = localize(item.text);
    }
  }
  return msg;
}

async function relay(input, output, transform) {
  for await (const line of createInterface({ input, crlfDelay: Infinity })) {
    if (!line.trim()) continue;
    const message = JSON.parse(line);
    const result = transform(message);
    if (!result) {
      process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: message.id, error: {
        code: -32602, message: 'Supply one uncompressed mxGraphModel, or one uncompressed page.',
      } }) + '\n');
      continue;
    }
    if (!output.write(JSON.stringify(result) + '\n')) await once(output, 'drain');
  }
  output.end();
}
for (const signal of ['SIGTERM', 'SIGINT']) process.on(signal, () => upstream.kill(signal));
upstream.on('exit', code => { process.exitCode = code ?? 1; process.stdin.destroy(); });
try {
  await Promise.all([relay(process.stdin, upstream.stdin, request), relay(upstream.stdout, process.stdout, response)]);
} finally {
  if (upstream.exitCode === null) upstream.kill();
}
